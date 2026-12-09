@echo off
chcp 65001 >nul
title AI剪辑 一键装依赖
echo ============================================================
echo  AI剪辑 依赖安装
echo.
echo  会装四样必需 + 一样可选（都装在本机 Python 里，不用编译）：
echo    faster-whisper   语音转写（出片必需）       约 200MB
echo    jieba            中文字幕分词，断句不切词    约 41MB
echo    Pillow           封面出图                    约 3MB
echo    pyJianYingDraft  生成剪映工程（出片核心）     约 1MB
echo    opencv-python-headless 【可选】贴纸避让人脸     约 25MB
echo                     不装也能出片，只是贴纸可能压脸
echo                     装了才能用 45%% 的大贴纸而不挡脸
echo.
echo  有离线依赖包会先试离线包（不联网）：
echo    设 JY_DEPS_DIR 指向包目录，或把包放到 本目录\deps\
echo.
echo  平时不用双击这个：同事第一次开跑，AI 会自动装齐。
echo  只有自动装失败（断网 / 公司网拦了 / 没权限），才用这个手动兜底。
echo.
echo  另外会检查 ffmpeg（读时长/抽帧要用）。这个不能自动装，
echo  没装的话下面会告诉你放哪、怎么配。
echo ============================================================
echo.

set PY=python
where python >nul 2>nul || set PY=py
where %PY% >nul 2>nul || goto nopython

set PKGS=faster-whisper jieba Pillow pyJianYingDraft
set PKG_OPT=opencv-python-headless

echo [0/5] 先看有没有离线依赖包...
set WH=
if defined JY_DEPS_DIR if exist "%JY_DEPS_DIR%\wheels" set WH=%JY_DEPS_DIR%\wheels
if not defined WH if exist "%~dp0deps\wheels" set WH=%~dp0deps\wheels
if not defined WH goto online
echo   用离线包：%WH%
%PY% -m pip install --no-cache-dir --upgrade --no-index --find-links "%WH%" %PKGS%
if not errorlevel 1 goto pkgs_ok
echo   离线包装不上（多半是 Python 大版本和打包机不一致），改用在线源...
:online
echo.
echo [1/5] 装 Python 包（腾讯云镜像）...
%PY% -m pip install --no-cache-dir --upgrade %PKGS% -i https://mirrors.cloud.tencent.com/pypi/simple
if not errorlevel 1 goto pkgs_ok

echo.
echo [2/5] 换阿里云镜像重试...
%PY% -m pip install --no-cache-dir --upgrade %PKGS% -i https://mirrors.aliyun.com/pypi/simple
if not errorlevel 1 goto pkgs_ok

echo.
echo [3/5] 用默认源重试...
%PY% -m pip install --no-cache-dir --upgrade %PKGS%
if not errorlevel 1 goto pkgs_ok

echo.
echo [4/5] 还是不行，改成装到当前用户目录（不需要管理员权限）...
%PY% -m pip install --user --no-cache-dir --upgrade %PKGS% -i https://mirrors.cloud.tencent.com/pypi/simple
if not errorlevel 1 goto pkgs_ok

echo.
echo [失败] 四个办法都没装成。可能原因：
echo   1. 电脑没联网          — 联上网再双击本文件
echo   2. 公司网络拦了 PyPI   — 找 IT 要 pip 代理，或让人给离线包
echo   3. 没装 Python 3.9 以上 — 装的时候勾选 Add Python to PATH
echo   4. Python 里没有 pip   — 先跑：python -m ensurepip --upgrade
pause
exit /b 1

:pkgs_ok
echo.
echo [可选] 装 opencv（贴纸避让人脸用，不装只是贴纸可能压脸）...
%PY% -m pip install --no-cache-dir --upgrade %PKG_OPT% -i https://mirrors.cloud.tencent.com/pypi/simple >nul 2>nul
if errorlevel 1 %PY% -m pip install --no-cache-dir --upgrade %PKG_OPT% >nul 2>nul
if errorlevel 1 (
  echo   没装上。不影响出片，但贴纸不会避让人脸，'45%%' 的大贴纸可能挡脸。
  echo   想补装：%PY% -m pip install %PKG_OPT%
) else (
  echo   opencv 装好了，贴纸会避让人脸。
)
echo.
echo [包已装好] 验证三个包都能导入...
%PY% -c "import jieba,PIL,pyJianYingDraft;print('  jieba',jieba.__version__,'/ Pillow',PIL.__version__,'/ pyJianYingDraft OK')"
%PY% -c "import faster_whisper;print('  faster-whisper OK')" || echo   [!] faster-whisper 没装上：出片前会自动重试，或看 install_asr.cmd
if errorlevel 1 goto pkg_bad
echo.
echo 检查 ffmpeg ...
%PY% -c "import shutil,sys; sys.exit(0 if shutil.which('ffmpeg') else 1)"
if errorlevel 1 goto noff
echo   ffmpeg 在 PATH 里，OK
goto selftest

:pkg_bad
echo [警告] 有包装上了但导入失败，可能是版本冲突。
echo   把上面那行报错发给技术同事看一下。
pause

:noff
echo.
echo [缺 ffmpeg] 自测能过，但读时长/抽帧/出工程要用到，必须补上。
echo   办法一（推荐）：下载 ffmpeg，解压到任意盘的 work\tools\ffmpeg\
echo                  （例如 D:\work\tools\ffmpeg，或 G:\work\tools\ffmpeg；
echo                    脚本会按盘符自己找，不限定 D 盘）
echo                  也可以设环境变量  FFMPEG_PATH=你的ffmpeg目录
echo   办法二：把 ffmpeg.exe 所在目录加进系统 PATH
echo   验证：新开一个命令窗口敲  ffmpeg -version  ，有版本号就对了
echo.

:selftest
echo.
echo [自测] 跑一遍，最后一行「结论：X/X 通过」并且没有「✗」才算真装好 ...
echo ------------------------------------------------------------
%PY% "%~dp0scripts\selftest.py"
echo ------------------------------------------------------------
echo.
echo ============================================================
echo  装完了。然后这么用：
echo.
echo   1) 把「原片 + 文案.txt」放进同一个文件夹
echo   2) 让 WorkBuddy 里的 AI 说：帮我跑这个文件夹
echo      （AI 会自动配对、出任务单、抽帧拼图给你看）
echo   3) 你看完拼图，AI 会换掉不能用的素材，再出剪映工程
echo ============================================================
pause
exit /b 0

:nopython
echo.
echo [没找到 Python] 先装 Python 3.9 以上：
echo   https://www.python.org/downloads/
echo   安装时务必勾选「Add Python to PATH」，装完重新双击本文件。
pause
exit /b 1
