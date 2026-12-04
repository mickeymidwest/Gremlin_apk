import pytest
import json
import subprocess
import os
from pathlib import Path

@pytest.fixture
def strm_doctor_cmd():
    return ["python3", "-m", "strm_doctor"]

@pytest.fixture
def media_dir(tmp_path):
    return tmp_path

def create_file(directory, name, content=""):
    file_path = directory / name
    file_path.write_text(content)
    return file_path

def run_strm_doctor(cmd, target_dir, args=None):
    full_cmd = cmd + [str(target_dir)] + (args if args else [])
    result = subprocess.run(full_cmd, capture_output=True, text=True)
    return result

@pytest.mark.parametrize("args, expected_exit", [
    ([], 0),  # Healthy
    (["--json"], 0),  # Healthy JSON
])
def test_healthy_directory(strm_doctor_cmd, media_dir, args, expected_exit):
    create_file(media_dir, "movie1.strm", "http://example.com/movie1.mp4")
    create_file(media_dir, "movie1.nfo", "metadata")
    create_file(media_dir, "movie2.strm", "https://example.com/movie2.mp4")
    create_file(media_dir, "movie2.nfo", "metadata")
    
    result = run_strm_doctor(strm_doctor_cmd, media_dir, args)
    assert result.returncode == expected_exit
    if args and "--json" in args:
        data = json.loads(result.stdout)
        assert data["scanned"] == 2
        assert data["healthy"] is True

def test_non_existent_directory(strm_doctor_cmd):
    result = run_strm_doctor(strm_doctor_cmd, "/non/existent/path/random/12345")
    assert result.returncode == 2

@pytest.mark.parametrize("file_name, content, issue_key", [
    ("empty.strm", "", "empty_strm"),
    ("whitespace.strm", "   \n  ", "empty_strm"),
    ("malformed.strm", "ftp://example.com", "malformed_strm"),
    ("malformed_space.strm", "http:// example.com", "malformed_strm"),
    ("missing_nfo.strm", "http://example.com/file.mp4", "missing_nfo"),
])
def test_issues_detection(strm_doctor_cmd, media_dir, file_name, content, issue_key):
    # Setup: create a valid file to ensure we are testing specific issues
    create_file(media_dir, "valid.strm", "http://valid.com")
    create_file(media_dir, "valid.nfo", "data")
    
    # Create the problematic file
    create_file(media_dir, file_name, content)
    if issue_key == "missing_nfo":
        # Ensure no .nfo exists for this specific file
        pass
    else:
        # For other issues, ensure no .nfo exists to avoid noise if logic was different
        # but the spec says missing_nfo is specifically about the .nfo file.
        pass

    result = run_strm_doctor(strm_doctor_cmd, media_dir, ["--json"])
    assert result.returncode == 1
    data = json.loads(result.stdout)
    assert issue_key in data
    assert len(data[issue_key]) > 0

def test_duplicates_detection(strm_doctor_cmd, media_dir):
    # Duplicate names: "Movie (2023).strm" and "Movie.strm"
    # Normalization: strip year, punctuation, whitespace, case-insensitive
    create_file(media_dir, "Movie (2023).strm", "http://a.com/1")
    create_file(media_dir, "movie.strm", "http://a.com/2")
    create_file(media_dir, "Movie! 2023.strm", "http://a.com/3")
    
    # All these should normalize to "movie"
    create_file(media_dir, "Movie (2023).nfo", "...")
    create_file(media_dir, "movie.nfo", "...")
    create_file(media_dir, "Movie! 2023.nfo", "...")

    result = run_strm_doctor(strm_doctor_cmd, media_dir, ["--json"])
    assert result.returncode == 1
    data = json.loads(result.stdout)
    assert "duplicates" in data
    # Check if 'movie' is one of the keys in duplicates
    found_duplicate = False
    for key in data["duplicates"]:
        if key.lower() == "movie":
            found_duplicate = True
            assert len(data["duplicates"][key]) >= 2
    assert found_duplicate

def test_human_readable_output(strm_doctor_cmd, media_dir):
    create_file(media_dir, "bad.strm", "not-a-url")
    result = run_strm_doctor(strm_doctor_cmd, media_dir)
    assert result.returncode == 1
    assert "malformed_strm" in result.stdout or "malformed" in result.stdout.lower()
