#!/usr/bin/env python3
"""Rename rover/rover references to rover in the rover-agent-free project."""

import os
import re
import sys

PROJECT_DIR = r"C:\Users\rishi\Agent\rover-agent-free"

# Files to process (exclude binary/generated)
EXCLUDED = {'.git', '.venv', '__pycache__', 'data', 'logs', 'artifacts', 'checkpoints', 'missions', 'pentest', 'staging_area', 'staging_integration', 'subagents', '.remember'}

def should_skip(path):
    """Check if path should be skipped."""
    parts = path.split(os.sep)
    for part in parts:
        if part in EXCLUDED:
            return True
    return False

def find_files(root):
    """Find all files to process."""
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        # Skip excluded directories
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED]
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            if should_skip(fpath):
                continue
            files.append(fpath)
    return files

def rename_in_file(filepath, old, new):
    """Rename old -> new in a file, return True if changed."""
    try:
        with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
            content = f.read()
    except Exception:
        return False

    if old not in content:
        return False

    # Don't replace in CHANGES.md (historical record)
    if 'CHANGES.md' in filepath and old in content:
        return False

    new_content = content.replace(old, new)
    if new_content != content:
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(new_content)
        return True
    return False

def main():
    old_names = ['rover', 'rover', 'rover', 'rover', 'rover-agent-free', 'rover-agent-free', 'rover-agent-free']
    new_name = 'rover'

    files = find_files(PROJECT_DIR)
    print(f"Found {len(files)} files to check")

    total_changes = 0
    for fpath in files:
        for old in old_names:
            if rename_in_file(fpath, old, new_name):
                total_changes += 1
                print(f"  Changed: {os.path.relpath(fpath, PROJECT_DIR)}")

    print(f"\nTotal changes made: {total_changes}")

if __name__ == '__main__':
    main()