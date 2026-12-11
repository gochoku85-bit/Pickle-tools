@echo off
setlocal EnableExtensions
title mellojoy-race
cd /d "%~dp0"

echo ==============================================
echo  メロジョイ 12時速購入（PC版）
echo ==============================================
echo.

set "PYCMD="
where py >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"

if not defined PYCMD goto :try_python
goto :check_version

:try_python
where python >nul 2>nul
if not errorlevel 1 set "PYCMD=python"

:check_version
if not defined PYCMD goto :no_python

%PYCMD% -c "import sys; sys.exit(0 if sys.version_info >= (3,7) else 1)" >nul 2>nul
if errorlevel 1 goto :no_python

%PYCMD% -c "import flask, requests" >nul 2>nul
if not errorlevel 1 goto :run

echo 必要な部品（flask, requests）をインストールします。初回のみ1～2分かかることがあります。
echo.
%PYCMD% -m pip install --disable-pip-version-check -r requirements.txt
%PYCMD% -c "import flask, requests" >nul 2>nul
if not errorlevel 1 goto :run

echo.
echo 通常のインストールができなかったため、このフォルダ専用の環境（.venv）を作ります。
echo.
%PYCMD% -m venv .venv
if not exist ".venv\Scripts\python.exe" goto :setup_failed
set "PYCMD=.venv\Scripts\python.exe"
%PYCMD% -m pip install --disable-pip-version-check -r requirements.txt
%PYCMD% -c "import flask, requests" >nul 2>nul
if not errorlevel 1 goto :run
goto :setup_failed

:run
echo.
%PYCMD% app.py
echo.
echo アプリを終了しました。この画面は閉じてかまいません。
echo.
pause
exit /b 0

:no_python
echo Python 3 が見つかりませんでした。
echo.
echo https://www.python.org/downloads/windows/ からPython 3をインストールしてください。
echo インストール画面の「Add python.exe to PATH」にチェックを入れてください。
echo インストール後、このファイルをもう一度ダブルクリックしてください。
echo.
pause
exit /b 1

:setup_failed
echo.
echo 準備に失敗しました。README.txt の「うまく動かないとき」を見てください。
echo.
pause
exit /b 1
