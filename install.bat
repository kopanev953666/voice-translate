@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo === Установка Voice Translate ===
echo.

set "PY="
where py >nul 2>nul && py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "PY=python"
)

if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys" >nul 2>nul || (
    echo Окружение .venv повреждено - создаю заново...
    rmdir /s /q ".venv"
  )
)

if not exist ".venv\Scripts\python.exe" (
  if not defined PY (
    echo Не найден Python 3.11 или новее.
    echo Установите его с https://www.python.org/downloads/ ^(галочка "Add python.exe to PATH"^) и запустите install.bat снова.
    goto :fail
  )
  echo Создаю окружение .venv...
  %PY% -m venv .venv || goto :fail
)

echo Устанавливаю библиотеки ^(нужен интернет, 1-3 минуты^)...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || goto :fail

echo Создаю ярлык на рабочем столе...
".venv\Scripts\python.exe" -m voicetranslate --create-desktop-shortcut || goto :fail

echo.
echo Готово. Запускайте программу ярлыком "Voice Translate" на рабочем столе.
if /i not "%~1"=="/quiet" pause
exit /b 0

:fail
echo.
echo Установка не удалась - см. сообщения выше.
if /i not "%~1"=="/quiet" pause
exit /b 1
