"""
Projet 09 - Conception et validation d'un plan de reprise d'activité (DRP) Oracle 19c.

Application de supervision et de démonstration :
analyse d'impact, objectifs de reprise, sauvegardes RMAN, copie hors site,
simulation de sinistre, restauration, contrôles d'intégrité, mesure du RTO et du RPO.

Lancement : streamlit run app.py   (terminal ouvert en administrateur)
"""
import datetime
import json
import os
import shutil
import subprocess

import pandas as pd
import streamlit as st

# =========================================================
# CHEMINS ET CONSTANTES
# =========================================================
ORACLE_SID = "ORCL1"
RMAN_TARGET = 'sys/DrpSys2026@//localhost:1521/orcl1'
BASE_DIR = r"D:\Backup_Oracle"
RMAN_DIR = os.path.join(BASE_DIR, "RMAN")
FRA_DIR = os.path.join(BASE_DIR, "FRA")
CLOUD_DIR = os.path.join(BASE_DIR, "Cloud_Copy")
CLOUD_RMAN = os.path.join(CLOUD_DIR, "RMAN")
CLOUD_FRA = os.path.join(CLOUD_DIR, "FRA")
CLOUD_LOGS = os.path.join(CLOUD_DIR, "Logs")

DATAFILE = r"D:\ORACLE_DATA\HOPITAL01.DBF"

LOGS_DIR = os.path.join(BASE_DIR, "Logs")
INCIDENT_LOG = os.path.join(LOGS_DIR, "incident.log")
HIST_CSV = os.path.join(LOGS_DIR, "historique.csv")
STATE_FILE = os.path.join(LOGS_DIR, "etat_demo.json")
REPORT_FILE = os.path.join(LOGS_DIR, "rapport_rpo_rto.md")

KEYS = ["PATIENTS", "MEDECINS", "RENDEZ_VOUS", "CONSULTATIONS", "HASH_RDV"]
COUNT_KEYS = ["PATIENTS", "MEDECINS", "RENDEZ_VOUS", "CONSULTATIONS"]
DT_FMT = "%d/%m/%Y %H:%M:%S"
PERSIST_KEYS = ["initial_state", "panne_ts", "backup_ts", "rto_target_min", "rpo_target_rows", "last_result"]

for _d in (RMAN_DIR, FRA_DIR, CLOUD_RMAN, CLOUD_FRA, CLOUD_LOGS, LOGS_DIR):
    os.makedirs(_d, exist_ok=True)

BACKUP_SCRIPT = f"""
CONFIGURE CONTROLFILE AUTOBACKUP ON;
CONFIGURE CONTROLFILE AUTOBACKUP FORMAT FOR DEVICE TYPE DISK TO '{RMAN_DIR}\\CTL_%F';
CONFIGURE CHANNEL DEVICE TYPE DISK FORMAT '{RMAN_DIR}\\BKP_%U';
BACKUP PLUGGABLE DATABASE ORCLPDB;
SQL 'ALTER SYSTEM ARCHIVE LOG CURRENT';
BACKUP ARCHIVELOG ALL;
BACKUP CURRENT CONTROLFILE;
LIST BACKUP SUMMARY;
"""

PURGE_SCRIPT = """
CROSSCHECK BACKUP;
CROSSCHECK ARCHIVELOG ALL;
DELETE NOPROMPT EXPIRED BACKUP;
DELETE NOPROMPT BACKUP;
DELETE NOPROMPT ARCHIVELOG ALL;
"""


# =========================================================
# FONCTIONS SYSTEME
# =========================================================
def _popen_text(command: str, text_in: str):
    try:
        env = os.environ.copy()
        env["NLS_LANG"] = "AMERICAN_AMERICA.AL32UTF8"  # messages en anglais, sortie UTF-8 lisible
        if ORACLE_SID:
            env["ORACLE_SID"] = ORACLE_SID
        env.pop("ORACLE_PDB_SID", None)  # évite la redirection automatique vers ORCLPDB
        proc = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=True,
        )
        out, err = proc.communicate(input=text_in)
        return out or "", err or ""
    except Exception as exc:
        return "", str(exc)


def run_sql(sql_text: str):
    """Exécute du SQL via sqlplus / as sysdba sur CDB$ROOT."""
    return _popen_text("sqlplus -s / as sysdba", (sql_text or "") + "\nEXIT;\n")


def run_rman(rman_text: str):
    """Exécute des commandes RMAN via EZConnect vers CDB$ROOT (orcl1)."""
    return _popen_text(f'rman target "{RMAN_TARGET}"', (rman_text or "") + "\nEXIT;\n")


def get_current_container() -> str | None:
    """Retourne le nom du conteneur actif via la connexion CDB$ROOT."""
    # Force explicitement ALTER SESSION SET CONTAINER=CDB$ROOT pour éviter toute session héritée sur ORCLPDB
    out, _ = run_sql(
        """
        SET HEADING OFF FEEDBACK OFF PAGESIZE 0 VERIFY OFF
        ALTER SESSION SET CONTAINER=CDB$ROOT;
        SELECT 'CON_NAME=' || SYS_CONTEXT('USERENV', 'CON_NAME') FROM DUAL;
        """
    )
    for line in out.splitlines():
        if line.strip().startswith("CON_NAME="):
            return line.strip().split("=", 1)[1].strip()
    return None


def run_cmd(cmd: str):
    """Exécute une commande Windows et retourne (code, stdout, stderr)."""
    try:
        res = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        return int(res.returncode), res.stdout or "", res.stderr or ""
    except Exception as exc:
        return 1, "", str(exc)


def pdb_status():
    """Retourne 'ORCLPDB/READ WRITE' si la PDB existe, sinon None."""
    out, _ = run_sql(
        """
        SET HEADING OFF FEEDBACK OFF PAGESIZE 0 VERIFY OFF
        SELECT 'PDB_STATUS=' || name || '/' || open_mode FROM v$pdbs WHERE name = 'ORCLPDB';
        """
    )
    for line in out.splitlines():
        if line.strip().startswith("PDB_STATUS="):
            return line.strip().split("=", 1)[1]
    return None


def get_hospital_state():
    """Effectifs des tables et empreinte d'intégrité de rendez_vous."""
    sql = """
    SET HEADING OFF FEEDBACK OFF PAGESIZE 0 VERIFY OFF
    ALTER SESSION SET CONTAINER=ORCLPDB;
    SELECT 'PATIENTS=' || COUNT(*) FROM hopital.patients;
    SELECT 'MEDECINS=' || COUNT(*) FROM hopital.medecins;
    SELECT 'RENDEZ_VOUS=' || COUNT(*) FROM hopital.rendez_vous;
    SELECT 'CONSULTATIONS=' || COUNT(*) FROM hopital.consultations;
    SELECT 'HASH_RDV=' || NVL(SUM(ORA_HASH(id_rdv||id_patient||id_medecin||date_rdv)), 0) FROM hopital.rendez_vous;
    """
    out, _ = run_sql(sql)
    state = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.strip().split("=", 1)
            if k.strip() in KEYS:
                state[k.strip()] = v.strip()
    return state if len(state) == len(KEYS) else None


def count_files(folder: str) -> int:
    if not folder or not os.path.exists(folder):
        return 0
    return sum(len(files) for _, _, files in os.walk(folder))


def now() -> datetime.datetime:
    return datetime.datetime.now()


def fmt_duration(sec) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    return f"{m} min {s:02d} s"


def to_int(value) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return 0


def append_history(action: str, status: str, details: str):
    header_needed = not os.path.exists(HIST_CSV) or os.path.getsize(HIST_CSV) == 0
    safe = (details or "").replace(";", ",").replace("\n", " ").strip()
    with open(HIST_CSV, "a", encoding="utf-8") as f:
        if header_needed:
            f.write("horodatage;action;statut;details\n")
        f.write(f"{now().strftime('%Y-%m-%d %H:%M:%S')};{action};{status};{safe}\n")


def log_incident(text: str):
    with open(INCIDENT_LOG, "a", encoding="utf-8") as f:
        f.write(text + "\n")


# =========================================================
# ETAT PERSISTANT (survit à un rechargement de la page)
# =========================================================
def save_state():
    data = {}
    for k in PERSIST_KEYS:
        v = st.session_state.get(k)
        data[k] = v.isoformat() if isinstance(v, datetime.datetime) else v
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_state():
    defaults = {
        "initial_state": None,
        "panne_ts": None,
        "backup_ts": None,
        "rto_target_min": 15,
        "rpo_target_rows": 0,
        "last_result": None,
        "rman_val_log": "",
        "restore_log": "",
    }
    saved = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
        except Exception:
            saved = {}
    for k, default in defaults.items():
        if k in st.session_state:
            continue
        v = saved.get(k, default)
        if k in ("panne_ts", "backup_ts") and isinstance(v, str):
            try:
                v = datetime.datetime.fromisoformat(v)
            except ValueError:
                v = None
        st.session_state[k] = v


# =========================================================
# CONFIGURATION DE LA PAGE ET STYLE
# =========================================================
st.set_page_config(page_title="Projet 09 | Plan de reprise Oracle", layout="wide", initial_sidebar_state="expanded")
load_state()

st.markdown(
    """
    <style>
        @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=Source+Serif+4:wght@500;600;700&display=swap');

        html, body, [class*="css"] { font-family: 'IBM Plex Sans', sans-serif; }
        #MainMenu, footer { visibility: hidden; }

        .stApp { background: #f4f6f8; color: #12263a; }
        .block-container { padding-top: 2rem; max-width: 1280px; }

        h1, h2, h3, .page-title, .section-title { font-family: 'Source Serif 4', serif; color: #12263a; }

        /* Barre latérale */
        [data-testid="stSidebar"] { background: #12263a; }
        [data-testid="stSidebar"] * { color: #dbe4ee !important; }
        [data-testid="stSidebar"] hr { border-color: #2c4560; }
        [data-testid="stSidebar"] .stButton button {
            background: transparent; border: 1px solid #5d7894; color: #ffffff !important; border-radius: 3px;
        }
        [data-testid="stSidebar"] .stButton button:hover { background: #1d3a56; border-color: #8aa4bf; }
        .side-title { font-family: 'Source Serif 4', serif; font-size: 1.15rem; font-weight: 600; margin-bottom: .4rem; }

        /* En-tête */
        .page-header { border-bottom: 2px solid #12263a; padding-bottom: .9rem; margin-bottom: 1.1rem; }
        .page-title { font-size: 2rem; font-weight: 700; line-height: 1.2; margin: 0 0 .35rem 0; }
        .page-sub { font-size: .98rem; color: #43566b; max-width: 62rem; margin: 0; line-height: 1.5; }

        /* Bandeau d'avancement */
        .flow { display: flex; gap: .75rem; margin: 0 0 1.4rem 0; }
        .flow-step { flex: 1; border-top: 4px solid #c3ced9; padding-top: .45rem; }
        .flow-step.done { border-top-color: #0b6e69; }
        .flow-step.alert { border-top-color: #a4262c; }
        .flow-name { font-weight: 600; font-size: .95rem; }
        .flow-state { font-size: .85rem; color: #5a6c80; }
        .flow-step.done .flow-state { color: #0b6e69; }
        .flow-step.alert .flow-state { color: #a4262c; }

        /* Sections */
        [data-testid="stVerticalBlockBorderWrapper"] { background: #ffffff; border-color: #d5dce4 !important; border-radius: 4px; }
        .section-title { font-size: 1.2rem; font-weight: 600; margin: 0 0 .25rem 0; }
        .muted-note { color: #52657a; font-size: .92rem; line-height: 1.5; margin: 0 0 .9rem 0; max-width: 60rem; }

        /* Indicateurs */
        [data-testid="stMetric"] { background: #f8fafb; border: 1px solid #d5dce4; border-left: 4px solid #12263a; padding: .7rem .9rem; border-radius: 3px; }
        [data-testid="stMetricLabel"] { color: #52657a; }
        [data-testid="stMetricValue"] { font-family: 'Source Serif 4', serif; font-size: 1.55rem; }

        /* Boutons */
        .stButton button[kind="primary"] { background: #12263a; border: 1px solid #12263a; color: #ffffff; border-radius: 3px; font-weight: 500; }
        .stButton button[kind="primary"]:hover { background: #0b6e69; border-color: #0b6e69; }
        .stButton button[kind="primary"]:disabled { background: #c3ced9; border-color: #c3ced9; color: #ffffff; }

        /* Onglets */
        .stTabs [data-baseweb="tab-list"] { gap: .25rem; border-bottom: 1px solid #c3ced9; }
        .stTabs [data-baseweb="tab"] { padding: .55rem 1rem; color: #43566b; font-weight: 500; }
        .stTabs [aria-selected="true"] { color: #12263a; }
        .stTabs [data-baseweb="tab-highlight"] { background-color: #0b6e69; height: 3px; }

        /* Verdict */
        .verdict { padding: .9rem 1.1rem; border-left: 5px solid; border-radius: 3px; margin: .5rem 0 1rem 0; }
        .verdict b { font-family: 'Source Serif 4', serif; font-size: 1.1rem; }
        .verdict p { margin: .2rem 0 0 0; font-size: .93rem; }
        .verdict.ok { background: #e8f3f2; border-color: #0b6e69; color: #08504c; }
        .verdict.ko { background: #f8eaea; border-color: #a4262c; color: #7c1c21; }
    </style>
    """,
    unsafe_allow_html=True,
)


def section(title: str, note: str = ""):
    html = f'<div class="section-title">{title}</div>'
    if note:
        html += f'<p class="muted-note">{note}</p>'
    st.markdown(html, unsafe_allow_html=True)


def verdict(ok: bool, title: str, text: str):
    cls = "ok" if ok else "ko"
    st.markdown(f'<div class="verdict {cls}"><b>{title}</b><p>{text}</p></div>', unsafe_allow_html=True)


def show_df(rows):
    st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True)


# =========================================================
# ACTIONS METIER
# =========================================================
def run_copy_offsite():
    """Copie RMAN, FRA et Logs vers Cloud_Copy et vérifie chaque destination."""
    opts = "/R:1 /W:1 /NP"
    jobs = [
        ("RMAN (backupsets, control file)", RMAN_DIR, CLOUD_RMAN, f'robocopy "{RMAN_DIR}" "{CLOUD_RMAN}" /MIR {opts}'),
        ("FRA (backupsets, archivelogs)", FRA_DIR, CLOUD_FRA, f'robocopy "{FRA_DIR}" "{CLOUD_FRA}" /MIR {opts}'),
        ("Journaux", LOGS_DIR, CLOUD_LOGS, f'robocopy "{LOGS_DIR}" "{CLOUD_LOGS}" /E {opts}'),
    ]
    rows, logs, all_ok = [], [], True
    t0 = now()
    with st.spinner("Copie vers le stockage de reprise en cours..."):
        for name, src, dst, cmd in jobs:
            n_src = count_files(src)
            if n_src == 0:
                # Garde-fou : on ne synchronise jamais une source vide (évite d'effacer la copie hors site).
                code, out, err = -1, "Source vide : copie ignorée.", ""
                statut = "Source vide"
            else:
                code, out, err = run_cmd(cmd)
                n_dst = count_files(dst)
                if code >= 8:
                    statut = f"Échec (code {code})"
                elif n_dst < n_src:
                    statut = "Copie incomplète"
                else:
                    statut = "Conforme"
            if statut != "Conforme":
                all_ok = False
            rows.append(
                {
                    "Élément": name,
                    "Fichiers source": n_src,
                    "Fichiers Cloud_Copy": count_files(dst),
                    "Statut": statut,
                }
            )
            logs.append(f"=== {name} (code {code}) ===\n{out}\n{err}")
    duration = (now() - t0).total_seconds()
    append_history(
        "COPIE_HORS_SITE",
        "SUCCES" if all_ok else "ECHEC",
        f"Duree={fmt_duration(duration)}; " + ", ".join(f"{r['Élément'].split(' ')[0]}={r['Statut']}" for r in rows),
    )
    if all_ok:
        verdict(True, "Copie hors site conforme", f"Les sauvegardes sont répliquées sur le stockage de reprise en {fmt_duration(duration)}.")
    else:
        verdict(False, "Copie hors site incomplète", "Consultez le tableau et le journal robocopy avant de simuler le sinistre.")
    show_df(rows)
    with st.expander("Journal robocopy"):
        st.text("\n".join(logs))


def run_backup():
    t0 = now()
    con_name = get_current_container()
    if con_name and con_name != "CDB$ROOT":
        verdict(
            False,
            f"Connexion sur {con_name} au lieu de CDB$ROOT",
            "Les commandes CONFIGURE et ARCHIVE LOG exigent CDB$ROOT. Vérifiez ORACLE_SID et la connexion SYSDBA.",
        )
        return

    # S'assure que le conteneur racine est actif avant de lancer RMAN
    run_sql("ALTER SESSION SET CONTAINER=CDB$ROOT;")
    with st.spinner("Sauvegarde RMAN de ORCLPDB, des archivelogs et du control file..."):
        out, err = run_rman(BACKUP_SCRIPT)
    ok = bool(out.strip()) and "RMAN-00569" not in out  # RMAN-00569 = début d'une pile d'erreurs
    if ok:
        st.session_state.backup_ts = now()
        save_state()
    append_history("BACKUP_RMAN", "SUCCES" if ok else "ECHEC", f"Duree={fmt_duration((now() - t0).total_seconds())}; fichiers RMAN={count_files(RMAN_DIR)}")
    if ok:
        verdict(True, "Sauvegarde RMAN terminée", f"{count_files(RMAN_DIR)} fichier(s) dans RMAN et {count_files(FRA_DIR)} dans FRA.")
    elif "RMAN-07536" in out or "ORA-65040" in out:
        verdict(False, "RMAN est connecté à la PDB", "Les commandes CONFIGURE et ARCHIVE LOG exigent une connexion à la racine (CDB$ROOT). Corrigez la connexion RMAN puis relancez.")
    else:
        verdict(False, "La sauvegarde RMAN a échoué", "Consultez le journal RMAN ci-dessous (mode ARCHIVELOG, droits administrateur).")
    with st.expander("Journal RMAN de la sauvegarde"):
        st.text(f"{out}\n{err}")


def run_purge():
    with st.spinner("Suppression des anciennes sauvegardes (RMAN et Cloud_Copy)..."):
        out, err = run_rman(PURGE_SCRIPT)
        for folder in (CLOUD_RMAN, CLOUD_FRA, os.path.join(CLOUD_DIR, "Datafile_Copy")):
            shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(CLOUD_RMAN, exist_ok=True)
        os.makedirs(CLOUD_FRA, exist_ok=True)
    for key in ("initial_state", "panne_ts", "backup_ts", "last_result"):
        st.session_state[key] = None
    save_state()
    append_history("PURGE_BACKUPS", "SUCCES", f"RMAN={count_files(RMAN_DIR)}, FRA={count_files(FRA_DIR)}, Cloud={count_files(CLOUD_DIR)}")
    verdict(True, "Anciennes sauvegardes supprimées", "Lancez maintenant une nouvelle sauvegarde RMAN, puis enregistrez l'état de référence.")
    with st.expander("Journal RMAN de la purge"):
        st.text(f"{out}\n{err}")


def run_disaster():
    with st.spinner("Fermeture de ORCLPDB et suppression des fichiers locaux..."):
        run_sql("ALTER PLUGGABLE DATABASE ORCLPDB CLOSE IMMEDIATE;")
        ts = now()
        st.session_state.panne_ts = ts
        st.session_state.last_result = None
        log_incident(f"\n--- INCIDENT ---\nPANNE={ts.strftime(DT_FMT)}")

        remove_err = ""
        if os.path.exists(DATAFILE):
            try:
                os.remove(DATAFILE)
            except Exception as exc:
                remove_err = str(exc)
        shutil.rmtree(RMAN_DIR, ignore_errors=True)
        shutil.rmtree(FRA_DIR, ignore_errors=True)
        os.makedirs(RMAN_DIR, exist_ok=True)
        os.makedirs(FRA_DIR, exist_ok=True)
        open_out, open_err = run_sql("ALTER PLUGGABLE DATABASE ORCLPDB OPEN;")

    save_state()
    append_history("SIMULATION_SINISTRE", "SINISTRE_CONFIRME", f"Heure={ts.strftime(DT_FMT)}")
    verdict(False, "Sinistre simulé", f"Panne enregistrée le {ts.strftime(DT_FMT)}. Les données locales sont supprimées, Cloud_Copy est préservé.")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Datafile HOPITAL01.DBF", "Supprimé" if not os.path.exists(DATAFILE) else "Présent")
    c2.metric("Fichiers RMAN locaux", count_files(RMAN_DIR))
    c3.metric("Fichiers FRA locaux", count_files(FRA_DIR))
    c4.metric("Fichiers Cloud_Copy", count_files(CLOUD_DIR))
    if remove_err:
        st.warning(f"Le datafile n'a pas pu être supprimé : {remove_err}")
    with st.expander("Erreur Oracle à l'ouverture de ORCLPDB (preuve du sinistre)"):
        st.code(f"{open_out}\n{open_err}", language="text")


def build_report(res: dict) -> str:
    lines = [
        "# Rapport de reprise - Projet 09 (Oracle 19c / RMAN)",
        "",
        f"Généré le : {res['generated_at']}",
        f"Sinistre : {res['panne']}  |  Fin de la reprise : {res['fin']}",
        "",
        "## Objectifs et résultats",
        "",
        "| Indicateur | Objectif | Résultat | Conformité |",
        "|---|---|---|---|",
        f"| RTO | {res['rto_target_min']} min | {fmt_duration(res['rto_sec'])} | {res['rto_status']} |",
        f"| RPO | {res['rpo_target_rows']} ligne(s) | {res['rpo_label']} | {res['rpo_status']} |",
        "",
        "## Contrôles d'intégrité",
        "",
        "| Contrôle | Résultat | Statut |",
        "|---|---|---|",
    ]
    lines += [f"| {c['Contrôle']} | {c['Résultat']} | {c['Statut']} |" for c in res["checks"]]
    lines += [
        "",
        "## État avant sinistre et après restauration",
        "",
        "| Indicateur | Avant sinistre | Après restauration | Statut |",
        "|---|---|---|---|",
    ]
    lines += [f"| {r['Indicateur']} | {r['Avant sinistre']} | {r['Après restauration']} | {r['Statut']} |" for r in res["compare"]]
    lines += ["", "## Durée des phases", "", "| Phase | Durée |", "|---|---|"]
    lines += [f"| {p['Phase']} | {p['Durée']} |" for p in res["phases"]]
    lines += ["", f"Conclusion : {'objectifs atteints' if res['overall_ok'] else 'objectifs non atteints'}."]
    return "\n".join(lines)


def run_restore():
    t_start = now()
    phases, logs = [], []

    with st.spinner("Phase 1 sur 3 : rapatriement des sauvegardes depuis Cloud_Copy..."):
        t = now()
        _, o1, e1 = run_cmd(f'robocopy "{CLOUD_RMAN}" "{RMAN_DIR}" /E /R:1 /W:1 /NP')
        _, o2, e2 = run_cmd(f'robocopy "{CLOUD_FRA}" "{FRA_DIR}" /E /R:1 /W:1 /NP')
        phases.append(("Rapatriement des sauvegardes", (now() - t).total_seconds()))
        logs += ["=== ROBOCOPY RMAN ===", o1, e1, "=== ROBOCOPY FRA ===", o2, e2]

    with st.spinner("Phase 2 sur 3 : restauration, récupération et ouverture de ORCLPDB..."):
        t = now()
        run_sql("ALTER PLUGGABLE DATABASE ORCLPDB CLOSE IMMEDIATE;")
        rman_out, rman_err = run_rman(
            f"""
            CATALOG START WITH '{RMAN_DIR}' NOPROMPT;
            CATALOG START WITH '{FRA_DIR}' NOPROMPT;
            CROSSCHECK BACKUP;
            RESTORE PLUGGABLE DATABASE ORCLPDB;
            RECOVER PLUGGABLE DATABASE ORCLPDB;
            """
        )
        open_out, open_err = run_sql(
            "ALTER PLUGGABLE DATABASE ORCLPDB OPEN;\nALTER PLUGGABLE DATABASE ALL SAVE STATE;"
        )
        phases.append(("Restauration, récupération et ouverture", (now() - t).total_seconds()))
        logs += ["=== RMAN ===", rman_out, rman_err, "=== SQL*PLUS OUVERTURE ===", open_out, open_err]

    with st.spinner("Phase 3 sur 3 : contrôles d'intégrité..."):
        t = now()
        status = pdb_status()
        final_state = get_hospital_state()
        phases.append(("Contrôles d'intégrité", (now() - t).total_seconds()))

    t_end = now()
    log_incident(f"DEBUT_RESTORE={t_start.strftime(DT_FMT)}\nFIN_RESTORE={t_end.strftime(DT_FMT)}")

    init = st.session_state.initial_state
    panne_ts = st.session_state.panne_ts
    rto_sec = (t_end - (panne_ts or t_start)).total_seconds()
    rto_target = int(st.session_state.rto_target_min)
    rpo_target = int(st.session_state.rpo_target_rows)

    compare, rows_lost = [], 0
    if init and final_state:
        for k in KEYS:
            same = init.get(k) == final_state.get(k)
            compare.append(
                {
                    "Indicateur": k,
                    "Avant sinistre": init.get(k, "n/d"),
                    "Après restauration": final_state.get(k, "n/d"),
                    "Statut": "Identique" if same else "Différent",
                }
            )
            if k in COUNT_KEYS:
                rows_lost += max(0, to_int(init.get(k)) - to_int(final_state.get(k)))

    open_ok = bool(status) and status.endswith("READ WRITE")
    counts_ok = bool(compare) and all(r["Statut"] == "Identique" for r in compare if r["Indicateur"] in COUNT_KEYS)
    hash_ok = bool(compare) and all(r["Statut"] == "Identique" for r in compare if r["Indicateur"] == "HASH_RDV")
    rto_ok = open_ok and rto_sec <= rto_target * 60
    rpo_ok = bool(compare) and rows_lost <= rpo_target

    def st_label(flag):
        return "Conforme" if flag else "Non conforme"

    checks = [
        {"Contrôle": "Ouverture de ORCLPDB en lecture/écriture", "Résultat": status or "Inaccessible", "Statut": st_label(open_ok)},
        {"Contrôle": "Effectifs des tables identiques à l'état de référence", "Résultat": "Identiques" if counts_ok else "Écart ou mesure impossible", "Statut": st_label(counts_ok)},
        {"Contrôle": "Empreinte d'intégrité HASH_RDV", "Résultat": "Identique" if hash_ok else "Différente ou mesure impossible", "Statut": st_label(hash_ok)},
    ]
    overall_ok = rto_ok and rpo_ok and open_ok and counts_ok and hash_ok

    res = {
        "generated_at": t_end.strftime(DT_FMT),
        "panne": panne_ts.strftime(DT_FMT) if panne_ts else "non enregistré",
        "fin": t_end.strftime(DT_FMT),
        "rto_sec": rto_sec,
        "tech_sec": (t_end - t_start).total_seconds(),
        "rto_target_min": rto_target,
        "rpo_target_rows": rpo_target,
        "rpo_label": f"{rows_lost} ligne(s) perdue(s)" if compare else "Non mesurable",
        "rto_status": st_label(rto_ok),
        "rpo_status": st_label(rpo_ok),
        "checks": checks,
        "compare": compare,
        "phases": [{"Phase": n, "Durée": fmt_duration(s)} for n, s in phases],
        "overall_ok": overall_ok,
    }
    st.session_state.last_result = res
    st.session_state.restore_log = "\n".join(logs)
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(build_report(res))
    append_history(
        "RESTAURATION",
        "SUCCES" if overall_ok else "PARTIEL",
        f"RTO={fmt_duration(rto_sec)}; RPO={res['rpo_label']}",
    )
    save_state()


def render_result(res: dict):
    if res["overall_ok"]:
        verdict(True, "Objectifs de reprise atteints", "La base restaurée a réussi les contrôles d'intégrité et respecte les objectifs de RTO et de RPO.")
    else:
        verdict(False, "Objectifs de reprise non atteints", "Au moins un contrôle ou un objectif n'est pas respecté. Consultez les tableaux et les journaux.")

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("RTO constaté", fmt_duration(res["rto_sec"]))
    k2.metric("RTO objectif", f"{res['rto_target_min']} min")
    k3.metric("RPO constaté", res["rpo_label"])
    k4.metric("RPO objectif", f"{res['rpo_target_rows']} ligne(s)")

    st.markdown("**Objectifs comparés aux résultats réels**")
    show_df(
        [
            {"Indicateur": "RTO", "Objectif": f"{res['rto_target_min']} min", "Résultat": fmt_duration(res["rto_sec"]), "Conformité": res["rto_status"]},
            {"Indicateur": "RPO", "Objectif": f"{res['rpo_target_rows']} ligne(s)", "Résultat": res["rpo_label"], "Conformité": res["rpo_status"]},
        ]
    )
    st.markdown("**Contrôles d'intégrité de la base restaurée**")
    show_df(res["checks"])
    if res["compare"]:
        st.markdown("**État avant sinistre et après restauration**")
        show_df(res["compare"])
    st.markdown("**Durée des phases**")
    show_df(res["phases"])
    st.caption(
        f"Le RTO est mesuré du sinistre ({res['panne']}) à la fin des contrôles ({res['fin']}). "
        f"Durée technique de la restauration seule : {fmt_duration(res['tech_sec'])}."
    )
    if st.session_state.restore_log:
        with st.expander("Journaux complets de la restauration (robocopy, RMAN, SQL*Plus)"):
            st.text(st.session_state.restore_log)
    if os.path.exists(REPORT_FILE):
        with open(REPORT_FILE, "r", encoding="utf-8") as f:
            st.download_button("Télécharger le rapport RPO/RTO", f.read(), file_name="rapport_rpo_rto.md", mime="text/markdown")


# =========================================================
# EN-TETE ET BANDEAU D'AVANCEMENT
# =========================================================
st.markdown(
    """
    <div class="page-header">
        <h1 class="page-title">Plan de reprise d'activité de la base Hôpital</h1>
        <p class="page-sub">
            Projet 09 : conception et validation d'un plan de reprise après sinistre pour Oracle 19c.
            Les sauvegardes RMAN sont copiées sur un stockage séparé, un sinistre majeur est simulé,
            puis la base est restaurée et contrôlée. Le RTO et le RPO mesurés sont comparés aux objectifs.
        </p>
    </div>
    """,
    unsafe_allow_html=True,
)


def step_html(name, state_text, css):
    return f'<div class="flow-step {css}"><div class="flow-name">{name}</div><div class="flow-state">{state_text}</div></div>'


_ref = st.session_state.initial_state is not None
_cloud = count_files(CLOUD_RMAN) > 0 and count_files(CLOUD_FRA) > 0
_panne = st.session_state.panne_ts is not None
_done = st.session_state.last_result is not None
st.markdown(
    '<div class="flow">'
    + step_html("1. Contrôle initial", "État de référence enregistré" if _ref else "À faire", "done" if _ref else "")
    + step_html("2. Copie hors site", "Cloud_Copy alimenté" if _cloud else "À faire", "done" if _cloud else "")
    + step_html("3. Sinistre", "Sinistre déclenché" if _panne else "En attente", "alert" if _panne else "")
    + step_html("4. Restauration et bilan", "Bilan disponible" if _done else "En attente", "done" if _done else "")
    + "</div>",
    unsafe_allow_html=True,
)

# =========================================================
# BARRE LATERALE
# =========================================================
with st.sidebar:
    st.markdown('<div class="side-title">Supervision</div>', unsafe_allow_html=True)
    st.markdown("Instance : `ORCL1`  \nPDB cible : `ORCLPDB`  \nTablespace : `HOPITAL_TS`")
    st.markdown("Stockage local : `D:\\Backup_Oracle`  \nStockage de reprise : `Cloud_Copy`")
    st.divider()
    if st.button("Actualiser l'état de la base", width='stretch'):
        s = pdb_status()
        if s:
            st.write(f"État : **{s}**")
        else:
            st.write("État : **ORCLPDB inaccessible**")
    st.divider()
    st.markdown('<div class="side-title">Fichiers locaux</div>', unsafe_allow_html=True)
    st.write(f"HOPITAL01.DBF : **{'présent' if os.path.exists(DATAFILE) else 'absent'}**")
    st.write(f"Fichiers RMAN : **{count_files(RMAN_DIR)}**")
    st.write(f"Fichiers FRA : **{count_files(FRA_DIR)}**")
    st.write(f"Total Cloud_Copy : **{count_files(CLOUD_DIR)}**")
    st.divider()
    st.markdown('<div class="side-title">Objectifs de reprise</div>', unsafe_allow_html=True)
    st.write(f"RTO cible : **{st.session_state.rto_target_min} min**")
    st.write(f"RPO cible : **{st.session_state.rpo_target_rows} ligne(s)**")

# =========================================================
# ONGLETS
# =========================================================
tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs(
    [
        "Analyse d'impact et objectifs",
        "Architecture de reprise",
        "Contrôle et copie hors site",
        "Simulation du sinistre",
        "Restauration et bilan",
        "Runbook et journaux",
    ]
)

# ---------------------------------------------------------
# 1. ANALYSE D'IMPACT ET OBJECTIFS
# ---------------------------------------------------------
with tab1:
    with st.container(border=True):
        section(
            "Services critiques et analyse d'impact",
            "Les services ci-dessous reposent sur les tables de la base Hôpital. La durée maximale d'interruption tolérable (MTD) "
            "fixe la limite que le RTO doit respecter. Valeurs de référence à adapter dans le rapport.",
        )
        show_df(
            [
                {"Service": "Dossiers patients", "Tables Oracle": "patients", "Criticité": "Critique", "Impact d'une indisponibilité": "Identification et historique du patient inaccessibles", "MTD": "4 h"},
                {"Service": "Consultations médicales", "Tables Oracle": "consultations", "Criticité": "Critique", "Impact d'une indisponibilité": "Actes médicaux non traçables", "MTD": "4 h"},
                {"Service": "Planification des rendez-vous", "Tables Oracle": "rendez_vous", "Criticité": "Haute", "Impact d'une indisponibilité": "Reports de soins et créneaux perdus", "MTD": "8 h"},
                {"Service": "Référentiel des médecins", "Tables Oracle": "medecins", "Criticité": "Haute", "Impact d'une indisponibilité": "Affectation des consultations impossible", "MTD": "8 h"},
            ]
        )

    with st.container(border=True):
        section(
            "Objectifs de reprise",
            "Ces deux objectifs servent de référence pour le bilan. Ils sont enregistrés et comparés aux valeurs mesurées après la restauration.",
        )
        c1, c2 = st.columns(2)
        c1.number_input("Objectif de RTO (minutes)", min_value=1, max_value=1440, step=1, key="rto_target_min")
        c2.number_input("Objectif de RPO (lignes de données perdues tolérées)", min_value=0, step=1, key="rpo_target_rows")
        save_state()
        show_df(
            [
                {"Élément": "Type de sauvegarde", "Choix retenu": "Sauvegarde complète de ORCLPDB, archivelogs et control file (RMAN)"},
                {"Élément": "Séparation des sauvegardes", "Choix retenu": "Copie vers Cloud_Copy, stockage distinct des fichiers de production"},
                {"Élément": "Récupération", "Choix retenu": "RESTORE puis RECOVER de la PDB avec les archivelogs, sans perte de transactions"},
                {"Élément": "Validation", "Choix retenu": "Effectifs des tables, empreinte HASH_RDV et ouverture en lecture/écriture"},
            ]
        )

    with st.container(border=True):
        section("Analyse des risques")
        show_df(
            [
                {"Risque": "Perte du datafile ou panne de disque", "Probabilité": "Moyenne", "Impact": "Élevé", "Mesure de maîtrise": "Sauvegarde RMAN et restauration de la PDB"},
                {"Risque": "Panne du serveur ou du site", "Probabilité": "Faible", "Impact": "Très élevé", "Mesure de maîtrise": "Copie hors hôte et procédure de reprise documentée"},
                {"Risque": "Erreur humaine ou suppression de données", "Probabilité": "Moyenne", "Impact": "Élevé", "Mesure de maîtrise": "Archivelogs et récupération à un instant donné"},
                {"Risque": "Rançongiciel", "Probabilité": "Moyenne", "Impact": "Très élevé", "Mesure de maîtrise": "Copie séparée des fichiers de production"},
                {"Risque": "Perte du stockage de sauvegarde", "Probabilité": "Faible", "Impact": "Très élevé", "Mesure de maîtrise": "Deux emplacements distincts et contrôle périodique par VALIDATE"},
            ]
        )

    with st.container(border=True):
        section("Matrice d'escalade des incidents")
        show_df(
            [
                {"Niveau": "1", "Déclencheur": "ORCLPDB indisponible ou erreur à l'ouverture", "Responsable": "Opérateur DBA", "Délai d'action": "Immédiat"},
                {"Niveau": "2", "Déclencheur": "Restauration non terminée à la moitié du RTO cible", "Responsable": "Responsable SI", "Délai d'action": "Dès le dépassement"},
                {"Niveau": "3", "Déclencheur": "RTO dépassé ou intégrité non conforme", "Responsable": "Direction, cellule de crise", "Délai d'action": "Dès le dépassement"},
            ]
        )

# ---------------------------------------------------------
# 2. ARCHITECTURE DE REPRISE
# ---------------------------------------------------------
with tab2:
    with st.container(border=True):
        section("Architecture de reprise", "Chaîne complète, de la base primaire à la validation de la base restaurée.")
        dot = r"""
        digraph DRP {
            rankdir=LR; bgcolor="transparent"; nodesep=0.5; ranksep=0.6;
            node [shape=box, style="filled", fontname="Helvetica", fontsize=11, color="#12263a", fillcolor="#ffffff", penwidth=1.2, margin="0.2,0.12"];
            edge [color="#52657a", fontname="Helvetica", fontsize=9, penwidth=1.2];
            DB   [label="Base primaire\nORCL1 / ORCLPDB\ndatafile HOPITAL01.DBF"];
            BKP  [label="Sauvegardes RMAN\nbackupsets, archivelogs\ncontrol file"];
            COPY [label="Stockage de reprise séparé\nCloud_Copy", fillcolor="#e8f3f2", color="#0b6e69"];
            REC  [label="Environnement de reprise\nCATALOG, RESTORE, RECOVER"];
            REST [label="Base restaurée\nORCLPDB en lecture/écriture"];
            VAL  [label="Validation\nintégrité, RTO, RPO", fillcolor="#e8f3f2", color="#0b6e69"];
            DB -> BKP [label="BACKUP"];
            BKP -> COPY [label="robocopy"];
            COPY -> REC [label="rapatriement"];
            REC -> REST [label="OPEN"];
            REST -> VAL [label="contrôles"];
        }
        """
        st.graphviz_chart(dot, width='stretch')

    with st.container(border=True):
        section("Correspondance avec l'architecture demandée")
        show_df(
            [
                {"Composant": "Base primaire Oracle", "Mise en oeuvre": "Oracle 19c, CDB ORCL1, PDB ORCLPDB, schéma hopital"},
                {"Composant": "Sauvegardes RMAN automatisées", "Mise en oeuvre": "Scripts RMAN exécutés depuis l'application (onglet Contrôle et copie hors site)"},
                {"Composant": "Stockage de reprise séparé", "Mise en oeuvre": "Dossier Cloud_Copy, répliqué avec robocopy"},
                {"Composant": "Site ou VM de reprise", "Mise en oeuvre": "Même machine physique, restauration depuis le stockage séparé (limite à indiquer dans le rapport)"},
                {"Composant": "Base restaurée", "Mise en oeuvre": "RESTORE et RECOVER de ORCLPDB, puis ouverture"},
                {"Composant": "Validation applicative", "Mise en oeuvre": "Effectifs des tables, empreinte HASH_RDV, mesure du RTO et du RPO"},
            ]
        )

# ---------------------------------------------------------
# 3. CONTROLE ET COPIE HORS SITE
# ---------------------------------------------------------
with tab3:
    with st.container(border=True):
        section(
            "Contrôle initial de la base",
            "Vérifie que ORCLPDB existe, enregistre l'état de référence (effectifs et empreinte HASH_RDV) "
            "et valide les sauvegardes avec RESTORE PLUGGABLE DATABASE ORCLPDB VALIDATE.",
        )
        if st.button("Contrôler la base et valider les sauvegardes", type="primary", width='stretch'):
            status = pdb_status()
            if status is None:
                append_history("CONTROLE_INITIAL", "ECHEC", "ORCLPDB inexistante ou inaccessible")
                st.error("La base ORCLPDB n'existe pas ou n'est pas accessible.")
            else:
                with st.spinner("Lecture de la base et validation RMAN en cours..."):
                    state = get_hospital_state()
                    out, err = run_rman("CROSSCHECK BACKUP;\nRESTORE PLUGGABLE DATABASE ORCLPDB VALIDATE;")
                    st.session_state.rman_val_log = f"{out}\n{err}".strip()
                validated = bool(out.strip()) and "RMAN-00569" not in out
                if state:
                    st.session_state.initial_state = state
                    save_state()
                    append_history("CONTROLE_INITIAL", "SUCCES" if validated else "PARTIEL", f"Base={status}; validation RMAN={'OK' if validated else 'a verifier'}")
                    if validated:
                        verdict(True, "Base contrôlée et sauvegardes valides", f"Base détectée : {status}. L'état de référence est enregistré.")
                    else:
                        verdict(False, "Base contrôlée, validation RMAN incomplète", "Aucune sauvegarde exploitable n'a été validée. Lancez une sauvegarde RMAN ci-dessous.")
                else:
                    append_history("CONTROLE_INITIAL", "ECHEC", f"Base={status}; lecture des tables impossible")
                    st.error(f"Base détectée ({status}) mais les tables ne sont pas lisibles. ORCLPDB doit être ouverte en lecture/écriture.")

        ref = st.session_state.initial_state
        if ref:
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Patients", ref["PATIENTS"])
            m2.metric("Médecins", ref["MEDECINS"])
            m3.metric("Rendez-vous", ref["RENDEZ_VOUS"])
            m4.metric("Consultations", ref["CONSULTATIONS"])
            st.code(f"HASH_RDV = {ref['HASH_RDV']}", language="text")
        if st.session_state.rman_val_log:
            with st.expander("Journal de validation RMAN"):
                st.text(st.session_state.rman_val_log)

    with st.container(border=True):
        section(
            "Sauvegarde RMAN",
            "Sauvegarde complète de ORCLPDB, archivelogs et control file dans D:\\Backup_Oracle\\RMAN. "
            "Le redo en cours est archivé après la sauvegarde pour que la restauration soit complète.",
        )
        st.caption(
            f"Dernière sauvegarde lancée depuis l'application : "
            f"{st.session_state.backup_ts.strftime(DT_FMT) if st.session_state.backup_ts else 'aucune'}"
        )
        if st.button("Lancer la sauvegarde RMAN", type="primary", width='stretch'):
            run_backup()

        with st.expander("Purger les anciennes sauvegardes"):
            st.write(
                "Supprime les sauvegardes et archivelogs connus de RMAN, vide Cloud_Copy et réinitialise l'état de la démonstration. "
                "Les fichiers de la base ne sont pas touchés."
            )
            confirm_purge = st.checkbox("Je confirme la suppression des anciennes sauvegardes", key="confirm_purge")
            if st.button("Purger les sauvegardes", disabled=not confirm_purge, width='stretch'):
                run_purge()

    with st.container(border=True):
        section(
            "Copie hors site vers Cloud_Copy",
            "Réplique RMAN, FRA et les journaux vers le stockage de reprise, puis vérifie le nombre de fichiers de chaque destination. "
            "Une source vide n'est jamais synchronisée.",
        )
        if st.button("Copier vers Cloud_Copy", type="primary", width='stretch'):
            run_copy_offsite()

# ---------------------------------------------------------
# 4. SIMULATION DU SINISTRE
# ---------------------------------------------------------
with tab4:
    with st.container(border=True):
        section(
            "Simulation d'un sinistre majeur",
            "Ferme ORCLPDB, horodate la panne dans incident.log, supprime le datafile ainsi que les dossiers RMAN et FRA locaux, "
            "puis tente d'ouvrir la base pour prouver l'erreur Oracle. Cloud_Copy est conservé.",
        )
        prereq = [
            ("État de référence enregistré", st.session_state.initial_state is not None),
            ("Sauvegardes présentes en local (RMAN et FRA)", count_files(RMAN_DIR) > 0 and count_files(FRA_DIR) > 0),
            ("Sauvegardes présentes dans Cloud_Copy (RMAN)", count_files(CLOUD_RMAN) > 0),
            ("Sauvegardes présentes dans Cloud_Copy (FRA)", count_files(CLOUD_FRA) > 0),
        ]
        show_df([{"Pré-requis": n, "Statut": "Satisfait" if ok else "Manquant"} for n, ok in prereq])
        ready = all(ok for _, ok in prereq)
        if not ready:
            st.warning("Tous les pré-requis doivent être satisfaits avant de déclencher le sinistre.")
        confirm_panne = st.checkbox("Je confirme la suppression des fichiers locaux (datafile, RMAN, FRA)", key="confirm_panne")
        if st.button("Déclencher le sinistre", type="primary", width='stretch', disabled=not (ready and confirm_panne)):
            run_disaster()
        elif st.session_state.panne_ts:
            st.caption(f"Dernier sinistre simulé le {st.session_state.panne_ts.strftime(DT_FMT)}.")

# ---------------------------------------------------------
# 5. RESTAURATION ET BILAN
# ---------------------------------------------------------
with tab5:
    with st.container(border=True):
        section(
            "Restauration depuis le stockage de reprise",
            "Rapatrie RMAN et FRA depuis Cloud_Copy, catalogue les sauvegardes, restaure et récupère ORCLPDB, "
            "rouvre la base, puis compare l'état obtenu à l'état de référence.",
        )
        cloud_ready = count_files(CLOUD_RMAN) > 0 and count_files(CLOUD_FRA) > 0
        if not cloud_ready:
            st.warning("Cloud_Copy ne contient pas de sauvegardes : la restauration est impossible.")
        if st.button("Lancer la restauration et la vérification", type="primary", width='stretch', disabled=not cloud_ready):
            run_restore()
        if st.session_state.last_result:
            render_result(st.session_state.last_result)

# ---------------------------------------------------------
# 6. RUNBOOK ET JOURNAUX
# ---------------------------------------------------------
with tab6:
    with st.container(border=True):
        section("Runbook de reprise", "Procédure opérationnelle appliquée par l'application, utilisable manuellement.")
        show_df(
            [
                {"Étape": "1. Détection", "Action": "Constater l'indisponibilité de ORCLPDB (ORA-01157, ORA-01110)", "Commande ou contrôle": "ALTER PLUGGABLE DATABASE ORCLPDB OPEN;", "Responsable": "Opérateur DBA"},
                {"Étape": "2. Déclaration", "Action": "Ouvrir l'incident et horodater la panne", "Commande ou contrôle": "incident.log", "Responsable": "Opérateur DBA"},
                {"Étape": "3. Escalade", "Action": "Informer selon la matrice d'escalade", "Commande ou contrôle": "Onglet Analyse d'impact et objectifs", "Responsable": "Responsable SI"},
                {"Étape": "4. Évaluation", "Action": "Vérifier les sauvegardes du stockage de reprise", "Commande ou contrôle": "dir /s D:\\Backup_Oracle\\Cloud_Copy", "Responsable": "Opérateur DBA"},
                {"Étape": "5. Rapatriement", "Action": "Copier RMAN et FRA vers le stockage local", "Commande ou contrôle": "robocopy Cloud_Copy\\RMAN D:\\Backup_Oracle\\RMAN /E", "Responsable": "Opérateur DBA"},
                {"Étape": "6. Restauration", "Action": "Cataloguer, restaurer et récupérer la PDB", "Commande ou contrôle": "CATALOG START WITH; RESTORE PLUGGABLE DATABASE ORCLPDB; RECOVER PLUGGABLE DATABASE ORCLPDB;", "Responsable": "Opérateur DBA"},
                {"Étape": "7. Ouverture", "Action": "Ouvrir la PDB et conserver son état", "Commande ou contrôle": "ALTER PLUGGABLE DATABASE ORCLPDB OPEN; ALTER PLUGGABLE DATABASE ALL SAVE STATE;", "Responsable": "Opérateur DBA"},
                {"Étape": "8. Validation", "Action": "Comparer effectifs et HASH_RDV, valider avec le référent applicatif", "Commande ou contrôle": "Onglet Restauration et bilan", "Responsable": "DBA et référent applicatif"},
                {"Étape": "9. Clôture", "Action": "Mesurer le RTO et le RPO, produire le rapport", "Commande ou contrôle": "rapport_rpo_rto.md", "Responsable": "Responsable SI"},
            ]
        )

    left, right = st.columns(2)
    with left:
        with st.container(border=True):
            section("Historique des opérations")
            if os.path.exists(HIST_CSV) and os.path.getsize(HIST_CSV) > 0:
                try:
                    st.dataframe(pd.read_csv(HIST_CSV, sep=";"), width='stretch', hide_index=True)
                except Exception:
                    with open(HIST_CSV, "r", encoding="utf-8", errors="replace") as f:
                        st.text(f.read())
            else:
                st.info("Aucune opération enregistrée dans historique.csv.")
    with right:
        with st.container(border=True):
            section("Journal d'incident")
            if os.path.exists(INCIDENT_LOG) and os.path.getsize(INCIDENT_LOG) > 0:
                with open(INCIDENT_LOG, "r", encoding="utf-8", errors="replace") as f:
                    st.code(f.read(), language="text")
            else:
                st.info("Aucun incident enregistré dans incident.log.")
