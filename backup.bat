@echo off
set ORACLE_SID=ORCL1
set TWO_TASK=
set LOCAL=
for /f %%i in ('powershell -command "Get-Date -Format yyyyMMdd_HHmmss"') do set TS=%%i
set LOG=D:\Backup_Oracle\Logs\backup_%TS%.log
set HIST=D:\Backup_Oracle\Logs\historique.csv
if not exist "%HIST%" echo date;statut;log> "%HIST%"

rman target / cmdfile=D:\Backup_Oracle\Scripts\backup.rman log="%LOG%"
if %ERRORLEVEL%==0 (set ST=SUCCES) else (set ST=ECHEC)
echo %TS%;%ST%;%LOG%>> "%HIST%"

robocopy D:\Backup_Oracle\RMAN D:\Backup_Oracle\Cloud_Copy\RMAN /E /XO >nul
robocopy D:\Backup_Oracle\FRA D:\Backup_Oracle\Cloud_Copy\FRA /E /XO >nul
exit /b 0
