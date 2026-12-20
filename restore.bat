@echo off
set ORACLE_SID=ORCL1
set TWO_TASK=
set LOCAL=
echo DEBUT_RESTAURATION=%DATE% %TIME% >> D:\Backup_Oracle\Logs\incident.log
rman target / cmdfile=D:\Backup_Oracle\Scripts\restore.rman log=D:\Backup_Oracle\Logs\restore_last.log
echo FIN_RESTAURATION=%DATE% %TIME% >> D:\Backup_Oracle\Logs\incident.log
