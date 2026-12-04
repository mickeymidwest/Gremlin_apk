import os
import re
import json
from pathlib import Path

def normalize_name(name):
    # Remove year suffix (e.g., " (2023)", " 2023")
    name = re.sub(r'\s*[\(\[]?\d{4}[\)\]]?$', '', name)
    # Remove non-alphanumeric characters and lowercase
    name = re.sub(r'[^a-z0-9]+', '', name.lower())
    return name

def scan_directory(target_dir):
    target_path = Path(target_dir)
    if not target_path.exists() or not target_path.is_dir():
        raise ValueError("Target directory does not exist or is not a directory")

    scanned_count = 0
    empty_strm = []
    malformed_strm = []
    missing_nfo = []
    
    # For duplicates
    name_to_paths = {}

    for strm_file in target_path.rglob('*.strm'):
        scanned_count += 1
        rel_path = str(strm_file)
        
        # 1. Check empty_strm
        content = strm_file.read_text().strip()
        if not content:
            empty_strm.append(rel_path)
            continue

        # 2. Check malformed_strm
        # First non-empty line
        lines = strm_file.read_text().splitlines()
        first_line = next((line.strip() for line in lines if line.strip()), "")
        
        if not (first_line.startswith("http://") or first_line.startswith("https://")):
            malformed_strm.append(rel_path)
        elif " " in first_line:
             malformed_strm.append(rel_path)

        # 3. Check missing_nfo
        if not (strm_file.with_suffix('.nfo').exists()):
            missing_nfo.append(rel_path)

        # 4. Prepare for duplicates
        norm_name = normalize_name(strm_file.stem)
        if norm_name:
            if norm_name not in name_to_paths:
                name_to_paths[norm_name] = []
            name_to_paths[norm_name].append(rel_path)

    # Filter duplicates
    duplicates = {k: v for k, v in name_to_paths.items() if len(v) > 1}

    healthy = not (empty_strm or malformed_strm or missing_nfo or duplicates)

    return {
        "scanned": scanned_count,
        "healthy": healthy,
        "empty_strm": empty_strm,
        "malformed_strm": malformed_strm,
        "missing_nfo": missing_nfo,
        "duplicates": duplicates
    }