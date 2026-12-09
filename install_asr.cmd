@echo off
cd /d "%~dp0"
echo ================================================
echo  语音转写引擎 首次安装（只做一次，约 460MB）
echo  依赖：腾讯云镜像（实测最快）
echo  模型：hf-mirror.com 国内镜像
echo ================================================
echo.
python --version >nul 2>&1
if errorlevel 1 (
  echo [X] 没找到 Python。请先装 Python 3.10 以上，安装时勾选 Add to PATH。
  echo     装好后重新双击本文件。
  pause
  exit /b 2
)
echo 开始安装，请勿关闭窗口...
echo.
python "scripts\setup_asr.py" --auto
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" (
  echo [OK] 装好了。以后不用再双击这个文件。
) else (
  echo [X] 没装成功（退出码 %RC%）。把上面红色报错发给技术同事。
  echo     可以再双击一次重试，已下好的部分不会重复下。
)
echo.
pause
