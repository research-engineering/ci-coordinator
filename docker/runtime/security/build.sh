set -eu
set -o pipefail
umask 022
mkdir -p /out
chmod 755 /out
timeout 30 python -I -B /security/check_stdlib.py before > /out/stdlib-before.json
python -I -B /security/apply_stdlib.py
timeout 30 python -I -B /security/check_stdlib.py after > /out/stdlib-after.json
