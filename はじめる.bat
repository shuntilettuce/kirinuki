@echo off
rem 切り抜きツールを動かす。足りない物 (Python・ffmpeg・yt-dlp) があれば先に入れる。
rem ダブルクリックで開く。この窓を閉じるとツールが止まる。
cd /d "%~dp0"
title 切り抜きツール

rem ---- Python を探す ----
set "PY="
py -3 --version >nul 2>nul && set "PY=py -3"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY (
  echo Python が入っていないので、入れます。少し時間がかかります。
  winget install -e --id Python.Python.3.13 --scope user --accept-source-agreements --accept-package-agreements
  if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
)
if not defined PY (
  echo.
  echo Python を入れられませんでした。
  echo https://www.python.org/downloads/ から入れて、もう一度この「はじめる.bat」を開いてください。
  pause
  exit /b 1
)

rem ---- ffmpeg を探す ----
where ffmpeg >nul 2>nul
if errorlevel 1 if not exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" (
  echo ffmpeg が入っていないので、入れます。
  winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
)

rem ---- yt-dlp などを入れる。yt-dlp は YouTube の変更に合わせてよく新しくなるので、毎回新しくする ----
echo 準備をしています...
%PY% -m pip install --upgrade --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  echo.
  echo 必要な物を入れられませんでした。インターネットにつながっているか確かめて、もう一度開いてください。
  pause
  exit /b 1
)

rem ---- 起動 ----
%PY% -X utf8 app.py
if errorlevel 1 pause
