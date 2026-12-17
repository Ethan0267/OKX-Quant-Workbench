#!/bin/zsh
cd -- "${0:A:h}" || exit 1

typeset -a pythons
pythons=(.venv/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3)
for python_bin in "${pythons[@]}"; do
    if [[ -x "$python_bin" ]] && "$python_bin" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        exec "$python_bin" -B app.py --open
    fi
done

print -u2 '交易台需要 Python 3.9 或更高版本。安装后请重新双击「启动.command」。'
exit 1
