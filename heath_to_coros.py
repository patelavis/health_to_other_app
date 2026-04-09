import xml.etree.ElementTree as ET
import pandas as pd
import zipfile
import io
import os
from datetime import datetime, timedelta

# =================CONFIGURATION=================
INPUT_FILE = 'export.xml'  # Path to your Apple Health XML
MAX_ZIP_SIZE_BYTES = 195 * 1024 * 1024  # 195 MB (Safety buffer for 200MB limit)
# ===============================================

def parse_health_data(xml_file):
    """
    Efficiently parses the XML to extract Workouts and Heart Rate data.
    Uses iterparse to handle large files without eating all RAM.
    """
    print(f"Reading {xml_file}... This may take a moment.")
    
    workouts = []
    heart_rates = []
    
    # Mapping Apple Health types to TCX Sport types
    # TCX Schema supports: Running, Biking, Other
    sport_map = {
        'HKWorkoutActivityTypeRunning': 'Running',
        'HKWorkoutActivityTypeWalking': 'Running', # COROS often treats walking as a run/hike
        'HKWorkoutActivityTypeCycling': 'Biking',
        'HKWorkoutActivityTypeSwimming': 'Other', # TCX standard is strict, swimming often goes to Other or custom extensions
    }

    context = ET.iterparse(xml_file, events=('end',))
    
    for event, elem in context:
        if elem.tag == 'Workout':
            # Extract workout metadata
            activity_type = elem.attrib.get('workoutActivityType', 'Other')
            sport = sport_map.get(activity_type, 'Other')
            
            workouts.append({
                'start': elem.attrib.get('startDate'),
                'end': elem.attrib.get('endDate'),
                'duration': elem.attrib.get('duration'),
                'distance': elem.attrib.get('totalDistance'),
                'energy': elem.attrib.get('totalEnergyBurned'),
                'sport': sport,
                'raw_type': activity_type
            })
            elem.clear() # Clear memory
            
        elif elem.tag == 'Record':
            # Extract only Heart Rate records
            if elem.attrib.get('type') == 'HKQuantityTypeIdentifierHeartRate':
                try:
                    val = float(elem.attrib.get('value'))
                    start_time = elem.attrib.get('startDate')
                    heart_rates.append({'time': start_time, 'bpm': int(val)})
                except (ValueError, TypeError):
                    pass
            elem.clear()

    print(f"Found {len(workouts)} workouts and {len(heart_rates)} heart rate records.")
    return workouts, heart_rates

def create_tcx_content(workout, hr_df):
    """
    Generates a TCX XML string for a single workout, including HR data.
    """
    # Parse timestamps
    start_dt = pd.to_datetime(workout['start'])
    end_dt = pd.to_datetime(workout['end'])
    
    # Filter HR data for this workout window
    # We use string comparison first for speed, then accurate datetime filter if needed
    mask = (hr_df['time'] >= start_dt) & (hr_df['time'] <= end_dt)
    workout_hr = hr_df.loc[mask]
    
    # Header
    tcx_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<TrainingCenterDatabase xmlns="http://garmin.com">',
        '  <Activities>',
        f'    <Activity Sport="{workout["sport"]}">',
        f'      <Id>{workout["start"]}</Id>',
        '      <Lap StartTime="' + workout['start'] + '">',
        f'        <TotalTimeSeconds>{workout["duration"]}</TotalTimeSeconds>',
        f'        <DistanceMeters>{float(workout["distance"])*1000 if workout["distance"] else 0}</DistanceMeters>',
        f'        <Calories>{int(float(workout["energy"])) if workout["energy"] else 0}</Calories>',
        '        <Track>'
    ]
    
    # Add Trackpoints (using HR timestamps)
    # If no HR data exists for the workout, we create a start and end point so the file isn't empty
    if workout_hr.empty:
        points = [start_dt, end_dt]
        bpms = [None, None]
    else:
        points = workout_hr['time']
        bpms = workout_hr['bpm']
        
    for t, bpm in zip(points, bpms):
        # Format time to ISO 8601 strict (Z at end usually preferred by parsers)
        t_str = t.strftime('%Y-%m-%dT%H:%M:%S.000Z')
        
        tcx_lines.append('          <Trackpoint>')
        tcx_lines.append(f'            <Time>{t_str}</Time>')
        if bpm:
            tcx_lines.append('            <HeartRateBpm>')
            tcx_lines.append(f'              <Value>{bpm}</Value>')
            tcx_lines.append('            </HeartRateBpm>')
        tcx_lines.append('          </Trackpoint>')

    # Footer
    tcx_lines.extend([
        '        </Track>',
        '      </Lap>',
        '    </Activity>',
        '  </Activities>',
        '</TrainingCenterDatabase>'
    ])
    
    return '\n'.join(tcx_lines)

def main():
    # 1. Parse Data
    if not os.path.exists(INPUT_FILE):
        print(f"Error: {INPUT_FILE} not found. Please verify the file name.")
        return

    workouts, hr_data = parse_health_data(INPUT_FILE)
    
    # 2. Convert HR list to DataFrame for fast filtering
    print("Processing timestamps...")
    hr_df = pd.DataFrame(hr_data)
    if not hr_df.empty:
        hr_df['time'] = pd.to_datetime(hr_df['time'], utc=True)
        hr_df = hr_df.sort_values('time')
    
    # 3. Create Zips
    zip_part = 1
    current_zip_size = 0
    current_zip_buffer = io.BytesIO()
    current_zip = zipfile.ZipFile(current_zip_buffer, 'w', zipfile.ZIP_DEFLATED)
    
    files_added = 0
    
    print("Generating TCX files and zipping...")
    
    for i, w in enumerate(workouts):
        # Generate individual TCX content
        tcx_content = create_tcx_content(w, hr_df)
        filename = f"workout_{pd.to_datetime(w['start']).strftime('%Y%m%d_%H%M%S')}.tcx"
        
        # Check size (approximation)
        file_size = len(tcx_content.encode('utf-8'))
        
        # If adding this file exceeds limit, save current zip and start new one
        if current_zip_size + file_size > MAX_ZIP_SIZE_BYTES:
            current_zip.close()
            
            # Write physical file
            zip_name = f'COROS_Import_Part{zip_part}.zip'
            with open(zip_name, 'wb') as f:
                f.write(current_zip_buffer.getvalue())
            print(f"Saved {zip_name} ({current_zip_size / 1024 / 1024:.2f} MB)")
            
            # Reset
            zip_part += 1
            current_zip_buffer = io.BytesIO()
            current_zip = zipfile.ZipFile(current_zip_buffer, 'w', zipfile.ZIP_DEFLATED)
            current_zip_size = 0
            
        # Add to zip
        current_zip.writestr(filename, tcx_content)
        current_zip_size += file_size
        files_added += 1
        
        if i % 100 == 0:
            print(f"Processed {i}/{len(workouts)} workouts...")

    # Save final zip
    if current_zip_size > 0:
        current_zip.close()
        zip_name = f'COROS_Import_Part{zip_part}.zip'
        with open(zip_name, 'wb') as f:
            f.write(current_zip_buffer.getvalue())
        print(f"Saved {zip_name} ({current_zip_size / 1024 / 1024:.2f} MB)")

    print(f"Done! Successfully converted {files_added} workouts.")

if __name__ == "__main__":
    main()
