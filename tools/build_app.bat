@echo off
rem Builds the Windows release: dist\PaceChannelBuilder-windows.zip (app + installer).
rem It builds in a temporary folder, so a running copy of the app is never touched.
rem Install or update with "Install Pace Channel Builder.cmd" inside the zip.
rem Build machine only: Python 3 + PyInstaller (py -3 -m pip install pyinstaller) and the
rem gyan.dev ffmpeg "release essentials" build unzipped in third_party\.
setlocal
cd /d "%~dp0\.."
set "OUT=%TEMP%\pace_app_build\release"
if exist "%OUT%" rmdir /s /q "%OUT%"
py -3 -m PyInstaller --noconfirm --windowed --name PaceChannelBuilder --paths tools --icon "%CD%\tools\pace_builder.ico" ^
  --hidden-import pace_huffman --hidden-import pace_si --hidden-import pace_transport --hidden-import extract_application_ram ^
  --hidden-import pace_teletext --hidden-import pace_subtitles --hidden-import pace_teletext_pages --hidden-import pace_hls_subtitles --hidden-import pace_geometry ^
  --add-data "%CD%\tools\radio.example.json;." ^
  --workpath "%TEMP%\pace_app_build" --distpath "%OUT%" --specpath "%TEMP%\pace_app_build" tools\pace_builder.pyw || exit /b 1
set "APP=%OUT%\PaceChannelBuilder"
mkdir "%APP%\tools" 2>nul
for /d %%D in (third_party\ffmpeg-*) do (
  copy /y "%%D\bin\ffmpeg.exe" "%APP%\tools\" >nul
  copy /y "%%D\bin\ffprobe.exe" "%APP%\tools\" >nul
  copy /y "%%D\bin\ffplay.exe" "%APP%\tools\" >nul
  copy /y "%%D\LICENSE" "%APP%\tools\FFMPEG_LICENSE.txt" >nul
  copy /y "%%D\README.txt" "%APP%\tools\FFMPEG_README.txt" >nul
)
if not exist "%APP%\tools\ffmpeg.exe" echo ffmpeg is missing from third_party & exit /b 1
if not exist third_party\yt-dlp.exe curl -sSL -o third_party\yt-dlp.exe https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe
copy /y third_party\yt-dlp.exe "%APP%\tools\" >nul || exit /b 1
copy /y tools\install_windows.cmd "%OUT%\Install Pace Channel Builder.cmd" >nul || exit /b 1
copy /y tools\install_windows.ps1 "%OUT%\" >nul || exit /b 1
if not exist dist mkdir dist
if exist dist\PaceChannelBuilder-windows.zip del dist\PaceChannelBuilder-windows.zip
"%SystemRoot%\System32\tar.exe" -a -c -f dist\PaceChannelBuilder-windows.zip -C "%OUT%" . || exit /b 1
echo Built dist\PaceChannelBuilder-windows.zip
