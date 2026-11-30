import os
import zipfile
from pathlib import Path
from fnmatch import fnmatch

# Read .gitignore patterns
gitignore_path = Path('.gitignore')
patterns = []
with open(gitignore_path, encoding='utf-8') as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith('#'):
            patterns.append(line)

def should_exclude(rel_path, patterns):
    path_parts = Path(rel_path).parts

    for pattern in patterns:
        if pattern.endswith('/'):
            dir_pattern = pattern[:-1]
            for part in path_parts:
                if fnmatch(part, dir_pattern):
                    return True
        elif '*' in pattern or '?' in pattern:
            if fnmatch(rel_path, pattern) or fnmatch(path_parts[-1], pattern):
                return True
        else:
            if rel_path == pattern or path_parts[-1] == pattern:
                return True
    return False

# Create zip
version = '3.2.14'
zip_name = 'backups/TeleWeave_v{}.zip'.format(version)

with zipfile.ZipFile(zip_name, 'w', zipfile.ZIP_DEFLATED) as zf:
    for root, dirs, files in os.walk('.'):
        # Skip hidden directories
        dirs[:] = [d for d in dirs if not d.startswith('.') and d != '__pycache__']

        for file in files:
            full_path = Path(root) / file
            rel_path = full_path.relative_to('.')
            rel_str = str(rel_path).replace('\\', '/')

            # Skip the zip file itself
            if rel_str == zip_name:
                continue

            if not should_exclude(rel_str, patterns):
                zf.write(full_path, rel_str)
                print('  Added: {}'.format(rel_str))
            else:
                print('  Excluded: {}'.format(rel_str))

print()
print('Created: {}'.format(zip_name))
print('Size: {} bytes'.format(os.path.getsize(zip_name)))