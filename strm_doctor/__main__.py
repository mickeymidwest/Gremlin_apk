import sys
import json
import argparse
from strm_doctor.scanner import scan_directory

def main():
    parser = argparse.ArgumentParser(description="Scan media directory for .strm and .nfo health issues.")
    parser.add_argument("target_dir", help="Directory to scan")
    parser.add_argument("--json", action="store_true", help="Output results in JSON format")
    
    args = parser.parse_args()

    try:
        results = scan_directory(args.target_dir)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        print(f"An unexpected error occurred: {e}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print(f"Scan complete. Scanned: {results['scanned']} files.")
        if results['healthy']:
            print("Library is healthy!")
        else:
            if results['empty_strm']:
                print(f"\nEmpty .strm files ({len(results['empty_strm'])}):")
                for f in results['empty_strm']: print(f"  - {f}")
            if results['malformed_strm']:
                print(f"\nMalformed .strm files ({len(results['malformed_strm'])}):")
                for f in results['malformed_strm']: print(f"  - {f}")
            if results['missing_nfo']:
                print(f"\nMissing .nfo files ({len(results['missing_nfo'])}):")
                for f in results['missing_nfo']: print(f"  - {f}")
            if results['duplicates']:
                print(f"\nDuplicate titles found ({len(results['duplicates'])}):")
                for name, paths in results['duplicates'].items():
                    print(f"  - {name}:")
                    for p in paths: print(f"    - {p}")

    if not results['healthy']:
        sys.exit(1)
    sys.exit(0)

if __name__ == "__main__":
    main()