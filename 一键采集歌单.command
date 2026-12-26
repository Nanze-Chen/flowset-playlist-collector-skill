#!/bin/bash
cd "$(dirname "$0")" || exit 1
python3 "scripts/collect_playlist.py"
echo ""
read -r -p "按回车键关闭窗口..."
