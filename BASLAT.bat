@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python bulunamadi, kuruluyor...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  echo Kurulum bitti. Bu dosyayi kapatip tekrar calistirin.
  pause
  exit /b
)
py -3 -c "import mss, PIL, winocr, deep_translator" >nul 2>nul
if errorlevel 1 (
  echo Paketler yukleniyor...
  py -3 -m pip install --upgrade mss pillow winocr deep-translator
)
start "" pyw -3 "%~dp0gta_ceviri.pyw"
