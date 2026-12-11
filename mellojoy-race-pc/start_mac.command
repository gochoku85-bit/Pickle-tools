#!/bin/bash
# メロジョイ 12時速購入（PC版・Mac用）
cd "$(dirname "$0")" || exit 1

echo "=============================================="
echo " メロジョイ 12時速購入（PC版）"
echo "=============================================="
echo

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 が見つかりませんでした。"
  echo
  echo "1) https://www.python.org/downloads/macos/ からPython 3をインストールする"
  echo "2) または、ターミナルで「xcode-select --install」を実行する"
  echo
  echo "インストール後、このファイルをもう一度ダブルクリックしてください。"
  echo
  read -r -p "Enterキーで閉じます..." _
  exit 1
fi

PY="python3"
if ! "$PY" -c "import flask, requests" >/dev/null 2>&1; then
  echo "必要な部品（flask, requests）をインストールします。初回のみ少し時間がかかります。"
  echo
  "$PY" -m pip install --user -r requirements.txt
  if ! "$PY" -c "import flask, requests" >/dev/null 2>&1; then
    echo
    echo "通常のインストールができなかったため、このフォルダ専用の環境（.venv）を作ります。"
    echo
    "$PY" -m venv .venv
    if [ -x ".venv/bin/python" ]; then
      PY=".venv/bin/python"
      "$PY" -m pip install -r requirements.txt
    fi
  fi
fi

if ! "$PY" -c "import flask, requests" >/dev/null 2>&1; then
  echo
  echo "準備に失敗しました。README.txt の「うまく動かないとき」を見てください。"
  echo
  read -r -p "Enterキーで閉じます..." _
  exit 1
fi

echo
"$PY" app.py
echo
echo "アプリを終了しました。この画面は閉じてかまいません。"
read -r -p "Enterキーで閉じます..." _
