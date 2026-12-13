@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Kontrol ediliyor, bekleyin...
(
echo Python:
py -3 --version
echo Paketler:
py -3 -c "import mss, PIL, winocr, deep_translator; print('Paketler tamam')"
echo Ceviri servisi testi:
py -3 -c "import cevirmen; print(cevirmen.test_all('Can I get a coffee?'))"
) > tani_sonuc.txt 2>&1
echo Bitti. tani_sonuc.txt dosyasinin icini bana gonderin.
pause
