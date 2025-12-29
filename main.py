import requests
import json
import os
import sys
import getpass
import tempfile
import subprocess
import time
import datetime

# Gestion de l'autocomplétion (Tabulation)
try:
    import readline
except ImportError:
    # Fallback pour Windows si pyreadline3 n'est pas installé
    try:
        import pyreadline3 as readline
    except ImportError:
        readline = None
        print("Note: Installez 'pyreadline3' pour activer l'autocomplétion (TAB).")

# Configuration
API_URL = "https://api.byflash.fr/index.php"

class BreakException(Exception): pass
class ContinueException(Exception): pass


# Couleurs
class Colors:
    HEADER = '\033[95m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    GREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'

# Manuel des commandes
MANUAL = {
    'ls': "Liste les fichiers et dossiers du répertoire actuel.",
    'cd': "Change de répertoire. Usage: cd <dossier> ou cd ..",
    'mkdir': "Crée un nouveau dossier. Usage: mkdir <nom>",
    'touch': "Crée un fichier vide (via éditeur). Usage: touch <nom>",
    'nano': "Édite un fichier. Usage: nano <fichier>",
    'cat': "Affiche le contenu d'un fichier. Usage: cat <fichier>",
    'cp': "Copie un fichier. Usage: cp <source> <destination>",
    'rm': "Supprime un fichier ou un dossier. Usage: rm <nom>",
    'history': "Affiche l'historique des commandes API.",
    'hi': "Affiche le détail d'une commande. Usage: hi <id>",
    'sh': "Exécute un script CloudSH. Usage: sh <script.sh> [args]",
    'rn': "Renomme un fichier. Usage: rn <ancien_nom> <nouveau_nom>",
    'info': "Affiche les métadonnées détaillées. Usage: info <nom>",
    'ps': "Affiche les processus (logs API) en cours.",
    'man': "Affiche ce manuel. Usage: man [commande]",
    'screen': "Lance une commande bash en arrière-plan.",
    'tasks': "Liste les tâches en cours.",
    'attach': "Affiche la sortie d'une tâche. Usage: attach <id>",
    'kill': "Arrête une tâche. Usage: kill <id>",
    'clear': "Efface l'écran.",
    'exit': "Se déconnecte et ferme le système."
}

class CloudOS:
    def __init__(self, vm_id="default"):
        self.vm_id = vm_id
        self.state_file = f"vm_state_{self.vm_id}.json"
        
        # État persistent (ce qui sera sauvegardé)
        self.token = None
        self.user_email = None
        self.current_group_id = None # None = Root
        self.current_group_name = "/"
        self.vars = {}
        self.functions = {}
        self.history = []
        self.history_id = 0
        
        # État non-persistent (recommence à zéro à chaque fois)
        self.tasks = {}
        self.task_id = 0
        self.last_exit_code = 0
        self.cache_files = [] 
        self.cache_folders = {}
    
# --- SAVE / LOAD STATE ---
    def load_state(self):
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, 'r') as f:
                    data = json.load(f)
                
                self.token = data.get('token')
                self.user_email = data.get('user_email')
                self.current_group_id = data.get('current_group_id')
                self.current_group_name = data.get('current_group_name', '/')
                self.vars = data.get('vars', {})
                self.functions = data.get('functions', {})
                self.history = data.get('history', [])
                self.history_id = data.get('history_id', 0)
                
                print(f"{Colors.GREEN}[SYSTEM] État de la VM '{self.vm_id}' restauré.{Colors.ENDC}")
                return True
            except Exception as e:
                print(f"{Colors.WARNING}[SYSTEM] Erreur chargement état: {e}{Colors.ENDC}")
        else:
            print(f"{Colors.BLUE}[SYSTEM] Nouvelle VM initialisée : '{self.vm_id}'{Colors.ENDC}")
        return False

    def save_state(self):
        data = {
            'token': self.token,
            'user_email': self.user_email,
            'current_group_id': self.current_group_id,
            'current_group_name': self.current_group_name,
            'vars': self.vars,
            'functions': self.functions,
            'history': self.history[-50:], # On garde les 50 dernières requêtes
            'history_id': self.history_id
        }
        try:
            with open(self.state_file, 'w') as f:
                json.dump(data, f, indent=2)
            print(f"{Colors.GREEN}[SYSTEM] État sauvegardé dans '{self.state_file}'.{Colors.ENDC}")
        except Exception as e:
            self.print_error(f"Echec sauvegarde: {e}")

    def check_token_validity(self):
        """Vérifie si le token sauvegardé est encore valide"""
        if not self.token: return False
        # On tente une requête légère silencieuse
        res = self._api_request('GET', 'files', params={'limit': 1})
        return res and res.get('success') is True

    def cmd_history(self):
        if not self.history:
            print("(Aucune commande)")
            return

        print(f"{Colors.HEADER}ID  CMD              CODE{Colors.ENDC}")
        for h in self.history:
            code = h["status_code"] if h["status_code"] else "-"
            print(f"{h['id']:<4}{h['command']:<18}{code}")

    def sh_echo(self, args, input_data=None):
        return " ".join(args) + "\n"
    
    def sh_exit(self, args):
        code = int(args[0]) if args else 0
        self.last_exit_code = code
        raise SystemExit(code)

    
    def sh_expand(self, text):
        text = text.replace("$?", str(self.last_exit_code))

        # paramètres $1, $2, $@
        for i in range(1, 10):
            text = text.replace(f"${i}", self.vars.get(str(i), ""))

        text = text.replace("$@", " ".join(self.vars.get("ARGS", [])))

        # variables $VAR
        for k, v in self.vars.items():
            text = text.replace(f"${k}", str(v))

        return text

    def sh_break(self):
        raise BreakException()

    def sh_continue(self):
        raise ContinueException()

    def sh_eval(self, expr):
        expr = self.sh_expand(expr)

        allowed = "0123456789+-*/(). <>=!&|"
        for c in expr:
            if c not in allowed:
                self.print_error("Expression invalide")
                return 0

        try:
            return eval(expr, {"__builtins__": None}, {})
        except:
            return 0

    def sh_assign(self, line):
        name, expr = line.split("=", 1)
        name = name.strip()
        val = self.sh_eval(expr.strip())
        self.vars[name] = val

    def sh_if(self, lines, i):
        cond = lines[i][2:].strip()
        result = self.sh_eval(cond)

        true_block = []
        false_block = []
        current = true_block

        i += 1
        while i < len(lines):
            l = lines[i].strip()

            if l == "then":
                i += 1
                continue
            elif l.startswith("elif"):
                if not result:
                    result = self.sh_eval(l[4:].strip())
                    current = true_block
                else:
                    current = []
            elif l == "else":
                current = false_block
            elif l == "fi":
                break
            else:
                current.append(l)

            i += 1

        if result:
            self.sh_run(true_block)
        else:
            self.sh_run(false_block)

        return i


    def sh_while(self, lines, i):
        cond = lines[i][5:].strip()
        body = []
        i += 1

        while i < len(lines):
            if lines[i].strip() == "done":
                break
            body.append(lines[i])
            i += 1

        while self.sh_eval(cond):
            try:
                self.sh_run(body)
            except BreakException:
                break
            except ContinueException:
                continue

        return i

    def sh_for(self, lines, i):
        parts = lines[i].split()
        var = parts[1]
        values = parts[3:]

        body = []
        i += 1

        while i < len(lines):
            l = lines[i].strip()
            if l == "do":
                i += 1
                continue
            if l == "done":
                break
            body.append(l)
            i += 1

        for v in values:
            self.vars[var] = v
            try:
                self.sh_run(body)
            except BreakException:
                break
            except ContinueException:
                continue


        return i


    def sh_switch(self, lines, i):
        expr = self.sh_expand(lines[i][7:].strip())
        i += 1

        while i < len(lines):
            l = lines[i].strip()
            if l.startswith("case"):
                val = self.sh_expand(l[4:].strip())
                i += 1
                body = []
                while lines[i].strip() not in ["break", "default"]:
                    body.append(lines[i])
                    i += 1
                if expr == val:
                    self.sh_run(body)
                    return i
            elif l == "default":
                i += 1
                body = []
                while lines[i].strip() != "break":
                    body.append(lines[i])
                    i += 1
                self.sh_run(body)
                return i
            i += 1

        return i

    def sh_exit(self, args):
        code = int(args[0]) if args else 0
        self.last_exit_code = code
        raise SystemExit(code)

    def run_script(self, filename, args):
        f = self._find_obj(filename)
        if not f:
            self.print_error("Script introuvable")
            return

        res = self._api_request('GET', 'download', params={'id': f['id']})

        # ✅ CORRECTION ICI
        if isinstance(res, dict) and 'content' in res:
            content = res['content']
        else:
            content = res  # bytes directs

        try:
            lines = content.decode().splitlines()
        except:
            self.print_error("Script non lisible")
            return

        # paramètres $1, $2, $@
        self.vars = {}
        for i, a in enumerate(args):
            self.vars[str(i+1)] = a
        self.vars["ARGS"] = args

        try:
            self.sh_run(lines)
        except SystemExit as e:
            print(f"[exit {e.code}]")


    def sh_run(self, lines):
        
        i = 0
        while i < len(lines):
            raw = lines[i]
            line = lines[i].strip()
            try:
                if not line or line.startswith("#"):
                    i += 1
                    continue

                if line in ("then", "do"):
                    i += 1
                    continue

                if line.startswith("func "):
                    name = line.split()[1]
                    body = []
                    i += 1
                    while lines[i].strip() != "}":
                        body.append(lines[i])
                        i += 1
                    self.functions[name] = body
                    i += 1
                    continue


                if "=" in line and not line.startswith(("if","while","for")):
                    self.sh_assign(line)

                elif line.startswith("if"):
                    i = self.sh_if(lines, i)

                elif line.startswith("while"):
                    i = self.sh_while(lines, i)

                elif line in self.functions:
                    self.sh_run(self.functions[line])


                elif line.startswith("for"):
                    i = self.sh_for(lines, i)

                elif line.startswith("switch"):
                    i = self.sh_switch(lines, i)
                elif line == "break":
                    self.sh_break()

                elif line == "continue":
                    self.sh_continue()

                elif line.startswith("source"):
                    self.sh_source(line.split()[1:])

                elif line.startswith("exit"):
                    self.sh_exit(line.split()[1:])

                else:
                    expanded = self.sh_expand(line)
                    self.run_shell(expanded)
            except BreakException:
                raise
            except ContinueException:
                raise
            except SystemExit:
                raise
            except Exception as e:
                self.last_exit_code = 1
                print(f"[CloudSH ERROR] line {i+1}: {raw}")
                print(f"  ↳ {e}")

            i += 1

    def _find_objs(self, name):
        return [o for o in self.cwd_objs if o["name"] == name]


    def sh_source(self, args):
        if not args:
            self.print_error("Usage: source <file.sh>")
            return

        f = self._find_obj(args[0])
        if not f:
            self.print_error("Fichier introuvable")
            return

        content = self._download_file(f['id'])
        lines = content.decode().splitlines()
        self.sh_run(lines)


    def sh_tail(self, args, input_data=None):
        if input_data is None:
            return ""

        n = 10
        if args and args[0].isdigit():
            n = int(args[0])

        lines = input_data.splitlines()
        return "\n".join(lines[-n:]) + "\n"

    def sh_cat(self, args, input_data=None):
        if not args:
            return ""

        f = self._find_obj(args[0])
        if not f:
            return ""

        res = self._api_request('GET', 'download', params={'id': f['id']})
        content = res.get('content')

        try:
            return content.decode()
        except:
            return ""

    def sh_ls(self, args, input_data=None):
        params = {'group_id': self.current_group_id} if self.current_group_id else {}
        res = self._api_request('GET', 'files', params=params)

        if not res.get('success'):
            return ""

        out = []
        for f in res['files']:
            if self.current_group_id is None and f.get('group_id'):
                continue
            out.append(f['name'])
        return "\n".join(out) + "\n"
    
    def _write_file(self, filename, content, append=False):
        f = self._find_obj(filename)
        existing = b""

        if f and append:
            res = self._api_request('GET', 'download', params={'id': f['id']})
            existing = res.get('content', b"")

        final = existing + content.encode()

        target_group = self.current_group_id
        if not target_group:
            if 'Home' not in self.cache_folders:
                self.cmd_mkdir(['Home'])
            target_group = self.cache_folders['Home']

        with tempfile.NamedTemporaryFile(delete=False, mode='wb') as tmp:
            tmp.write(final)
            tmp_path = tmp.name

        with open(tmp_path, 'rb') as f_up:
            files = {'file': (filename, f_up)}
            data = {'group_id': target_group}
            self._api_request('POST', 'upload', data=data, files=files)

        os.unlink(tmp_path)

    def run_shell(self, line):
        # Redirections
        append = False
        outfile = None

        if '>>' in line:
            line, outfile = line.split('>>', 1)
            append = True
        elif '>' in line:
            line, outfile = line.split('>', 1)

        if outfile:
            outfile = outfile.strip()

        parts = [p.strip() for p in line.split('|')]
        data = None

        for part in parts:
            tokens = part.split()
            cmd = tokens[0]
            args = [self.sh_expand(a) for a in tokens[1:]]

            tokens = part.split()
            if not tokens:
                continue

            cmd = tokens[0]
            args = tokens[1:]

            line = self.sh_expand(line)

            if cmd == 'echo':
                data = self.sh_echo(args, data)
            elif cmd == 'ls':
                data = self.sh_ls(args, data)
            elif cmd == 'cat':
                data = self.sh_cat(args, data)
            elif cmd == 'tail':
                data = self.sh_tail(args, data)
            else:
                self.print_error(f"Commande shell inconnue: {cmd}")
                self.last_exit_code = 1
                return
            
            self.last_exit_code = 0


        if outfile:
            self._write_file(outfile, data or "", append)
        else:
            print(data or "", end="")





    def cmd_screen(self, args):
        if not args:
            self.print_error("Usage: screen <commande bash>")
            return

        cmd = " ".join(args)
        self.task_id += 1
        tid = self.task_id

        try:
            proc = subprocess.Popen(
                cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )

            self.tasks[tid] = {
                "cmd": cmd,
                "process": proc,
                "start": datetime.datetime.now(),
                "stdout": "",
                "stderr": ""
            }

            self.print_success(f"Tâche #{tid} lancée en arrière-plan")

        except Exception as e:
            self.print_error(str(e))


    def _update_tasks(self):
        for t in self.tasks.values():
            proc = t["process"]
            if proc.poll() is None:
                try:
                    out = proc.stdout.read()
                    err = proc.stderr.read()
                    if out:
                        t["stdout"] += out
                    if err:
                        t["stderr"] += err
                except:
                    pass

    def cmd_tasks(self):
        self._update_tasks()

        if not self.tasks:
            print("(Aucune tâche)")
            return

        print(f"{Colors.HEADER}ID   STATUS     CMD{Colors.ENDC}")
        for tid, t in self.tasks.items():
            proc = t["process"]
            status = "RUNNING" if proc.poll() is None else f"EXIT({proc.returncode})"
            print(f"{tid:<4} {status:<10} {t['cmd']}")

    def cmd_attach(self, args):
        if not args:
            self.print_error("Usage: attach <id>")
            return

        try:
            tid = int(args[0])
            t = self.tasks[tid]
        except:
            self.print_error("Tâche introuvable")
            return

        self._update_tasks()

        print(f"{Colors.HEADER}--- STDOUT ---{Colors.ENDC}")
        print(t["stdout"] or "(vide)")

        if t["stderr"]:
            print(f"{Colors.FAIL}--- STDERR ---{Colors.ENDC}")
            print(t["stderr"])

    def cmd_kill(self, args):
        if not args:
            self.print_error("Usage: kill <id>")
            return

        try:
            tid = int(args[0])
            t = self.tasks[tid]
        except:
            self.print_error("Tâche introuvable")
            return

        proc = t["process"]
        if proc.poll() is None:
            proc.kill()
            self.print_success(f"Tâche #{tid} arrêtée")
        else:
            self.print_error("Tâche déjà terminée")


    def clear_screen(self):
        os.system('cls' if os.name == 'nt' else 'clear')

    def print_error(self, msg):
        print(f"{Colors.FAIL}[ERREUR] {msg}{Colors.ENDC}")

    def print_success(self, msg):
        print(f"{Colors.GREEN}[OK] {msg}{Colors.ENDC}")

    def _api_request(self, method, action, params=None, data=None, files=None):
        headers = {}
        if self.token:
            headers['Authorization'] = f"Bearer {self.token}"

        url = f"{API_URL}?action={action}"
        if params:
            for k, v in params.items():
                url += f"&{k}={v}"

        self.history_id += 1
        hist_entry = {
            "id": self.history_id,
            "command": f"{method} {action}",
            "url": url,
            "status_code": None,
            "response": None,
            "timestamp": datetime.datetime.now().isoformat()
        }

        try:
            if method == 'POST':
                if files:
                    resp = requests.post(url, headers=headers, data=data, files=files)
                else:
                    headers['Content-Type'] = 'application/json'
                    resp = requests.post(url, headers=headers, json=data)
            else:
                resp = requests.get(url, headers=headers)

            hist_entry["status_code"] = resp.status_code

            if 'application/json' in resp.headers.get('Content-Type', ''):
                try:
                    hist_entry["response"] = resp.json()
                except:
                    hist_entry["response"] = resp.text
            else:
                hist_entry["response"] = resp.content

            self.history.append(hist_entry)

            if resp.status_code != 200:
                return {'success': False, 'error': f"HTTP {resp.status_code}"}

            return hist_entry["response"]

        except Exception as e:
            hist_entry["response"] = str(e)
            self.history.append(hist_entry)
            return {'success': False, 'error': str(e)}


    # --- AUTOCOMPLETION ---
    def _update_cache(self):
        """Met à jour le cache des fichiers pour l'autocomplétion"""
        params = {}
        if self.current_group_id:
            params['group_id'] = self.current_group_id
        
        res = self._api_request('GET', 'files', params=params)
        self.cache_files = []
        self.cache_folders = {}

        if res.get('success'):
            files = res.get('files', [])
            
            # Si Root, on cherche les dossiers (groupes uniques)
            if self.current_group_id is None:
                # On doit faire une requête globale pour trouver tous les groupes
                # Note : Ce n'est pas opti pour la prod mais ok pour la simu
                all_res = self._api_request('GET', 'files')
                for f in all_res.get('files', []):
                    if f.get('group_id') and f.get('group_name'):
                        gname = f.get('group_name').replace('/', '')
                        if gname not in self.cache_folders:
                            self.cache_folders[gname] = f['group_id']
                
                # Fichiers orphelins (racine)
                self.cache_files = [f['name'] for f in files if not f.get('group_id')]
            else:
                # Dans un dossier
                self.cache_files = [f['name'] for f in files]

    def complete(self, text, state):
        """Fonction appelée par readline lors de l'appui sur TAB"""
        # Liste des commandes + Fichiers actuels + Dossiers actuels
        options = list(MANUAL.keys()) + self.cache_files + list(self.cache_folders.keys())
        matches = [opt for opt in options if opt.startswith(text)]
        return matches[state] if state < len(matches) else None

    # --- COMMANDS ---

    def cmd_hi(self, args):
        if not args:
            self.print_error("Usage: hi <id>")
            return

        try:
            hid = int(args[0])
        except:
            self.print_error("ID invalide")
            return

        for h in self.history:
            if h["id"] == hid:
                print(f"{Colors.HEADER}--- Command Detail ---{Colors.ENDC}")
                print(f"{Colors.BOLD}ID:{Colors.ENDC}        {h['id']}")
                print(f"{Colors.BOLD}Command:{Colors.ENDC}   {h['command']}")
                print(f"{Colors.BOLD}URL:{Colors.ENDC}       {h['url']}")
                print(f"{Colors.BOLD}HTTP:{Colors.ENDC}      {h['status_code']}")
                print(f"{Colors.BOLD}Time:{Colors.ENDC}      {h['timestamp']}")
                print(f"{Colors.BOLD}Response:{Colors.ENDC}")

                resp = h["response"]
                if isinstance(resp, (dict, list)):
                    print(json.dumps(resp, indent=2, ensure_ascii=False))
                else:
                    try:
                        print(resp.decode())
                    except:
                        print(resp)
                return

        self.print_error("Commande non trouvée")


    def login(self):
        self.clear_screen()
        print(f"{Colors.HEADER}=== BYFLASH CLOUD OS (VM: {self.vm_id}) ==={Colors.ENDC}")
        
        # TENTATIVE DE RESTAURATION
        if self.token:
            print("Vérification de la session précédente...")
            if self.check_token_validity():
                print(f"{Colors.GREEN}Session restaurée pour {self.user_email}{Colors.ENDC}")
                time.sleep(0.5)
                self.clear_screen()
                self._update_cache()
                return
            else:
                print(f"{Colors.WARNING}Session expirée.{Colors.ENDC}")
                self.token = None # Reset
        
        # Login normal (Code existant...)
        while not self.token:
            email = input("User: ")
            password = getpass.getpass("Password: ")
            res = self._api_request('POST', 'login', data={'email': email, 'password': password})
            if res.get('success'):
                self.token = res['api_token']
                self.user_email = res['email']
                print(f"\n{Colors.GREEN}Connecté.{Colors.ENDC}\n")
                time.sleep(1)
                self.clear_screen()
                self._update_cache()
            else:
                self.print_error(res.get('error', 'Login failed'))

    def cmd_ls(self):
        self._update_cache() # Rafraichir avant affichage
        print(f"Directory: {self.current_group_name}")
        
        # Affichage Dossiers
        for name in self.cache_folders:
            print(f"{Colors.BLUE}{name}/{Colors.ENDC}")
            
        # Affichage Fichiers
        # On refait une requête locale ou on utilise le cache, 
        # mais pour ls on veut les tailles, donc on refait la requête propre
        params = {'group_id': self.current_group_id} if self.current_group_id else {}
        res = self._api_request('GET', 'files', params=params)
        
        if res.get('success'):
            files = res.get('files', [])
            count = 0
            for f in files:
                # Filtrage racine strict
                if self.current_group_id is None and f.get('group_id'): continue
                
                size_str = f"{f['size']} b"
                if f['size'] > 1024: size_str = f"{round(f['size']/1024, 2)} Kb"
                
                lock = "🔒 " if f['has_password'] else ""
                print(f"{lock}{f['name']:<30} {size_str:>10}  {f['created_at']}")
                count += 1
            if count == 0 and not self.cache_folders:
                print("(Répertoire vide)")

    def cmd_man(self, args):
        if not args:
            print(f"{Colors.HEADER}Available Commands:{Colors.ENDC}")
            for cmd in MANUAL:
                print(f"{Colors.CYAN}{cmd:<10}{Colors.ENDC} : {MANUAL[cmd]}")
        else:
            cmd = args[0]
            if cmd in MANUAL:
                print(f"{Colors.BOLD}{cmd}{Colors.ENDC}: {MANUAL[cmd]}")
            else:
                self.print_error(f"Aucun manuel pour '{cmd}'")

    def cmd_info(self, args):
        if not args:
            self.print_error("Fichier manquant. Usage: info <fichier>")
            return
        
        f = self._find_obj(args[0])
        if not f:
            self.print_error("Fichier introuvable.")
            return

        print(f"{Colors.HEADER}--- File Metadata ---{Colors.ENDC}")
        print(f"{Colors.BOLD}ID:{Colors.ENDC}          {f['id']}")
        print(f"{Colors.BOLD}Name:{Colors.ENDC}        {f['name']}")
        print(f"{Colors.BOLD}Type:{Colors.ENDC}        {f.get('security_type', 'standard')}")
        print(f"{Colors.BOLD}Size:{Colors.ENDC}        {f['size']} bytes")
        print(f"{Colors.BOLD}Created:{Colors.ENDC}     {f['created_at']}")
        print(f"{Colors.BOLD}Downloads:{Colors.ENDC}   {f['download_count']}")
        print(f"{Colors.BOLD}Protected:{Colors.ENDC}   {'Yes' if f['has_password'] else 'No'}")
        print(f"{Colors.BOLD}Direct URL:{Colors.ENDC}  {f['download_url']}")

    def cmd_rn(self, args):
        if len(args) < 2:
            self.print_error("Usage: rn <ancien_nom> <nouveau_nom>")
            return
            
        old_name, new_name = args[0], args[1]
        f = self._find_obj(old_name)
        
        if not f:
            self.print_error("Fichier introuvable.")
            return
            
        res = self._api_request('POST', 'rename', data={'id': f['id'], 'new_name': new_name})
        if res.get('success'):
            self.print_success(f"Renommé: {old_name} -> {new_name}")
            self._update_cache()
        else:
            self.print_error(res.get('error'))

    def cmd_rm(self, args):
        if not args:
            self.print_error("Usage: rm <nom>")
            return
        
        target = args[0]
        
        # 1. Vérifier si c'est un dossier
        if target in self.cache_folders:
            gid = self.cache_folders[target]
            confirm = input(f"{Colors.WARNING}Voulez-vous supprimer le dossier '{target}' et son contenu ? (y/N): {Colors.ENDC}")
            if confirm.lower() == 'y':
                res = self._api_request('POST', 'delete', data={'id': gid, 'type': 'group'})
                if res.get('success'):
                    self.print_success("Dossier supprimé.")
                    self._update_cache()
                else:
                    self.print_error(res.get('error'))
            return

        # 2. Vérifier si c'est un fichier
        f = self._find_obj(target)
        if f:
            res = self._api_request('POST', 'delete', data={'id': f['id'], 'type': 'file'})
            if res.get('success'):
                self.print_success("Fichier supprimé.")
                self._update_cache()
            else:
                self.print_error(res.get('error'))
        else:
            self.print_error(f"'{target}' introuvable.")

    def cmd_cp(self, args):
        if len(args) < 2:
            self.print_error("Usage: cp <source> <destination>")
            return
        
        src_name = args[0]
        dest_name = args[1]
        
        f = self._find_obj(src_name)
        if not f:
            self.print_error(f"Source '{src_name}' introuvable.")
            return
            
        print(f"Copie en cours ({f['size']} bytes)...")
        
        # 1. Télécharger
        dl_res = self._api_request('GET', 'download', params={'id': f['id']})
        content = dl_res.get('content') if isinstance(dl_res, dict) else dl_res
        
        if not content:
            self.print_error("Impossible de lire la source.")
            return

        # 2. Uploader avec nouveau nom
        # Création fichier temporaire pour l'upload
        with tempfile.NamedTemporaryFile(delete=False, mode='wb') as tmp:
            tmp.write(content)
            tmp_path = tmp.name
            
        try:
            target_group = self.current_group_id
            if not target_group:
                # Gestion Root pour l'upload (voir limitation API)
                if 'Home' not in self.cache_folders:
                    self.cmd_mkdir(['Home'])
                target_group = self.cache_folders.get('Home')
                print(f"{Colors.WARNING}Copie redirigée vers 'Home' (Root en lecture seule pour l'upload).{Colors.ENDC}")

            with open(tmp_path, 'rb') as f_up:
                files = {'file': (dest_name, f_up)}
                data = {'group_id': target_group}
                res = self._api_request('POST', 'upload', params={'secure': 'compress'}, data=data, files=files)
                
                if res.get('success'):
                    self.print_success(f"Copié vers {dest_name}")
                    self._update_cache()
                else:
                    self.print_error(res.get('error'))
        finally:
            os.unlink(tmp_path)


    def cmd_cd(self, args):
        if not args: return
        target = args[0]
        
        if target == "..":
            self.current_group_id = None
            self.current_group_name = "/"
        elif target == "/":
            self.current_group_id = None
            self.current_group_name = "/"
        else:
            target_clean = target.replace('/', '')
            if target_clean in self.cache_folders:
                self.current_group_id = self.cache_folders[target_clean]
                self.current_group_name = f"/{target_clean}"
            else:
                self.print_error(f"Dossier '{target}' inexistant.")
        
        self._update_cache()

    def cmd_mkdir(self, args):
        if not args:
            self.print_error("Nom manquant.")
            return
        
        name = args[0]
        new_id = f"grp_{int(time.time())}"
        res = self._api_request('POST', 'update_group', data={'id': new_id, 'name': name, 'color': '#333'})
        if res.get('success'):
            self.print_success(f"Dossier '{name}' créé.")
            self._update_cache()
        else:
            self.print_error(res.get('error'))

    def cmd_nano(self, args):
        if not args: return
        filename = args[0]
        f = self._find_obj(filename)
        
        initial_content = b""
        file_id_to_del = None
        
        if f:
            print("Téléchargement...")
            res = self._api_request('GET', 'download', params={'id': f['id']})
            initial_content = res.get('content') if isinstance(res, dict) else res
            file_id_to_del = f['id']
        else:
            print("(Nouveau fichier)")

        with tempfile.NamedTemporaryFile(delete=False, mode='wb') as tmp:
            tmp.write(initial_content)
            tmp_path = tmp.name

        editor = 'notepad.exe' if os.name == 'nt' else 'nano'
        try:
            subprocess.call([editor, tmp_path])
        except:
            self.print_error(f"Éditeur {editor} introuvable.")
            return

        with open(tmp_path, 'rb') as f_read:
            new_content = f_read.read()

        if new_content != initial_content or not f:
            print("Sauvegarde...")
            # Gestion Root -> Home
            target_group = self.current_group_id
            if not target_group:
                if 'Home' not in self.cache_folders: self.cmd_mkdir(['Home'])
                target_group = self.cache_folders['Home']

            with open(tmp_path, 'rb') as f_up:
                files = {'file': (filename, f_up)}
                data = {'group_id': target_group}
                res = self._api_request('POST', 'upload', params={'secure': 'compress'}, data=data, files=files)
                
                if res.get('success'):
                    if file_id_to_del:
                        self._api_request('POST', 'delete', data={'id': file_id_to_del, 'type': 'file'})
                    self.print_success("Fichier sauvegardé.")
                    self._update_cache()
                else:
                    self.print_error(res.get('error'))
        
        os.unlink(tmp_path)

    # --- HELPERS ---
    def _find_obj(self, name):
        """Cherche un fichier dans le cache actuel (déjà filtré par dossier)"""
        # On doit regarder les vraies données API, le cache_files n'a que les noms
        params = {'group_id': self.current_group_id} if self.current_group_id else {}
        res = self._api_request('GET', 'files', params=params)
        
        if res.get('success'):
            for f in res['files']:
                # Vérification dossier
                if self.current_group_id is None and f.get('group_id'): continue
                if self.current_group_id and f.get('group_id') != self.current_group_id: continue
                
                if f['name'] == name:
                    return f
        return None

    def loop(self):
        self.load_state()
        self.login()
        
        # Setup Tab completion
        if readline:
            readline.set_completer(self.complete)
            readline.parse_and_bind("tab: complete")
        
        while True:
            try:
                path = self.current_group_name
                prompt = f"{Colors.GREEN}{self.user_email}{Colors.ENDC}:{Colors.BLUE}{path}{Colors.ENDC}$ "
                
                cmd_input = input(prompt).strip().split()
                if not cmd_input: continue
                
                cmd = cmd_input[0]
                args = cmd_input[1:]

                if any(x in " ".join(cmd_input) for x in ['|', '>', '>>']):
                    self.run_shell(" ".join(cmd_input))
                    continue

                if '=' in cmd_input[0]:
                    self.sh_assign(cmd_input[0])
                    continue


                if cmd in ['exit', 'quit']: 
                    self.save_state()
                    print("Déconnexion.")
                    break
                elif cmd == 'clear': self.clear_screen()
                elif cmd == 'sh':
                    if not args:
                        self.print_error("Usage: sh <script.sh> [args]")
                    else:
                        self.run_script(args[0], args[1:])

                elif cmd == 'ls': self.cmd_ls()
                elif cmd == 'cd': self.cmd_cd(args)
                elif cmd == 'mkdir': self.cmd_mkdir(args)
                elif cmd == 'nano': self.cmd_nano(args)
                elif cmd == 'rm': self.cmd_rm(args)
                elif cmd == 'rn': self.cmd_rn(args)
                elif cmd == 'cp': self.cmd_cp(args)
                elif cmd == 'info': self.cmd_info(args)
                elif cmd == 'history':
                    self.cmd_history()
                elif cmd == 'hi':
                    self.cmd_hi(args)

                elif cmd == 'man': self.cmd_man(args)
                # ps et cat simplifiés
                elif cmd == 'screen':
                    self.cmd_screen(args)
                elif cmd == 'tasks':
                    self.cmd_tasks()
                elif cmd == 'attach':
                    self.cmd_attach(args)
                elif cmd == 'kill':
                    self.cmd_kill(args)

                elif cmd == 'ps': 
                    print("PID\tCMD") 
                    logs = self._api_request('GET', 'logs').get('logs',[])
                    for l in logs: print(f"??\t{l['endpoint']} ({l['status_code']})")
                elif cmd == 'cat':
                    if not args: continue
                    f = self._find_obj(args[0])
                    if f: 
                        c = self._api_request('GET', 'download', params={'id': f['id']})
                        try: print(c['content'].decode()) 
                        except: print(c)
                    else: self.print_error("Introuvable")
                else:
                    print(f"Commande inconnue. Tapez 'man' pour l'aide.")

                if '|' in cmd_input or '>' in cmd_input:
                    self.run_shell(" ".join(cmd_input))
                    continue


            except KeyboardInterrupt:
                print("\n")
            except Exception as e:
                self.print_error(f"Crash loop: {e}")

if __name__ == "__main__":
    vm_id = "default"
    if len(sys.argv) > 1:
        vm_id = sys.argv[1]
    
    os_sys = CloudOS(vm_id)
    os_sys.loop()