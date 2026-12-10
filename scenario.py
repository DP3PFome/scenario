# -*- coding: utf-8 -*-
# NAO Scenario Studio: a window to run a scripted conversation between NAO robots.
# Every robot listens for keywords (speech recognition on the robot itself) and answers
# with the phrase from its scenario. Robots take turns in the order Robot 1, Robot 2, ...
# Run with Python 2.7:  C:\Python27\python.exe nao_scenario_gui.py
import json
import os
import threading
import time
import Queue
import Tkinter as tk
import ttk
import tkMessageBox
from ScrolledText import ScrolledText
from naoqi import ALProxy
import sys

MAX_ROBOTS = 6
# In an exe, keep the settings next to the exe file
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, "nao_scenario_settings.json")

def default_config():
    robots = []
    for i in range(MAX_ROBOTS):
        robots.append({"name": "Robot %d" % (i + 1), "ip": "", "port": 9561,
                       "pitch": 0.0, "speed": 85, "script": []})
    robots[0].update({
        "name": "Alex",
        "ip": "192.168.253.36",
        "script": [
            {"keyword": "do you like school",
             "reply": "Yes, I love learning. What is your favorite subject?"},
            {"keyword": "play a game",
             "reply": "Great idea! Tell me a joke!"},
            {"keyword": "by the chicken",
             "reply": "Ha ha ha! That was funny. Time to say goodbye, Max!"},
        ],
    })
    robots[1].update({
        "name": "Max",
        "ip": "192.168.253.2",
        "pitch": 1.3,
        "script": [
            {"keyword": "how are you",
             "reply": "Hello Alex! I am fine, thank you. Do you like school?"},
            {"keyword": "favorite subject",
             "reply": "I prefer history. Do you want to play a game?"},
            {"keyword": "tell me a joke",
             "reply": "Why did the robot cross the road? "
                      "Because it was programmed by the chicken!"},
            {"keyword": "say goodbye",
             "reply": "Bye Alex! It was nice talking to you."},
        ],
    })
    return {
        "num_robots": 2,
        "robots": robots,
        "starter": 0,
        "first_phrase": "Hello Max! Nice to meet you. Tell me, how are you?",
        "language": "English",
        "volume": 0.9,
        "min_confidence": 0.35,     # raise if robots react to noise, lower if they miss words
        "fallback_timeout": 12.0,   # seconds; answer anyway if the keyword was not heard (0 = off)
        "answer_delay": 1.0,        # pause before answering, seconds
        "disable_life": True,
        "wake_up": True,
    }


def to_text(value):
    # Always work with text, not raw bytes
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def norm(text):
    # Lowercase letters and digits only, so "Tell me, how are you?" matches "how are you"
    text = to_text(text).lower()
    chars = [ch if (ch.isalnum() or ch == "'") else " " for ch in text]
    return " ".join("".join(chars).split())


def parse_num(raw, cast, label, default, strict):
    try:
        return cast(to_text(raw).strip().replace(",", "."))
    except ValueError:
        if strict:
            raise ValueError("%s must be a number" % label)
        return default


def check_scenario(cfg):
    # Simulate the conversation and report keywords that are not in the previous phrase
    robots = cfg["robots"][:cfg["num_robots"]]
    n = len(robots)
    problems = []
    previous = norm(cfg["first_phrase"])
    steps = [0] * n
    idx = (cfg["starter"] + 1) % n
    total = 1   # the first phrase
    while steps[idx] < len(robots[idx]["script"]):
        r = robots[idx]
        item = r["script"][steps[idx]]
        if not norm(item["keyword"]):
            problems.append("%s, step %d: the keyword is empty" % (r["name"], steps[idx] + 1))
        elif norm(item["keyword"]) not in previous:
            problems.append("%s, step %d: the keyword \"%s\" is not in the previous phrase"
                            % (r["name"], steps[idx] + 1, item["keyword"]))
        previous = norm(item["reply"])
        steps[idx] += 1
        total += 1
        idx = (idx + 1) % n
    for i, r in enumerate(robots):
        left = len(r["script"]) - steps[i]
        if left > 0:
            problems.append("%s: %d phrase(s) will never be used because the dialog "
                            "ends earlier" % (r["name"], left))
    return problems, total


def setup_voice(tts, language, volume, speed, pitch):
    tts.setLanguage(str(language))   # NAOqi does not accept unicode
    tts.setVolume(max(0.0, min(1.0, float(volume))))
    tts.setParameter("speed", max(50, min(400, int(speed))))
    if pitch > 0:
        tts.setParameter("pitchShift", max(1.0, min(4.0, float(pitch))))


class ScenarioRunner(threading.Thread):
    # Runs the whole scenario in the background so the window stays alive

    def __init__(self, cfg, out):
        threading.Thread.__init__(self)
        self.daemon = True
        self.cfg = cfg
        self.out = out
        self.robots = cfg["robots"][:cfg["num_robots"]]
        self.n = len(self.robots)
        self.speak_lock = threading.Lock()      # only one robot talks at a time
        # "turn" is None until the first phrase is said, so nobody answers too early
        self.state = {"turn": None, "speaking": False, "last_end": time.time()}
        self.stop_event = threading.Event()

    def log(self, text):
        self.out.put(("log", text))

    def stop(self):
        self.stop_event.set()
        # Interrupt the speech right now, in a separate thread so the window does not freeze
        t = threading.Thread(target=self.stop_speech)
        t.daemon = True
        t.start()

    def stop_speech(self):
        for r in self.robots:
            tts = r.get("tts")
            if tts is not None:
                try:
                    tts.stopAll()
                except Exception:
                    pass

    def run(self):
        try:
            self.session()
        except Exception as e:
            self.log("ERROR: %s" % e)
        finally:
            self.stop_event.set()
            time.sleep(0.3)
            self.cleanup()
            self.out.put(("done", None))

    # ---------- robots ----------

    def connect(self, idx, r):
        cfg = self.cfg
        ip, port = str(r["ip"]), int(r["port"])
        r["idx"] = idx
        r["sub"] = "scenario_%d" % idx
        self.log("Connecting to %s (%s:%d)..." % (r["name"], ip, port))

        if cfg["disable_life"]:
            ALProxy("ALAutonomousLife", ip, port).setState("disabled")
        if cfg["wake_up"]:
            ALProxy("ALMotion", ip, port).wakeUp()

        tts = ALProxy("ALTextToSpeech", ip, port)
        setup_voice(tts, cfg["language"], cfg["volume"], r["speed"], r["pitch"])

        asr = ALProxy("ALSpeechRecognition", ip, port)
        try:
            asr.unsubscribe(r["sub"])   # leftover from a crashed run
        except Exception:
            pass
        asr.pause(True)
        asr.setLanguage(str(cfg["language"]))
        vocabulary = []
        for item in r["script"]:
            word = norm(item["keyword"]).encode("utf-8")
            if word and word not in vocabulary:
                vocabulary.append(word)
        if vocabulary:
            # Only the needed phrases + word spotting = much better accuracy
            asr.setVocabulary(vocabulary, True)
        try:
            asr.setAudioExpression(False)    # no beep when listening starts
            asr.setVisualExpression(False)   # no eye LED changes
        except Exception:
            pass
        asr.pause(False)
        if vocabulary:
            asr.subscribe(r["sub"])

        r["tts"] = tts
        r["asr"] = asr
        r["memory"] = ALProxy("ALMemory", ip, port)
        r["step"] = 0
        r["last"] = None
        r["subscribed"] = bool(vocabulary)
        self.clear_heard(r)
        self.log("%s is ready" % r["name"])

    def cleanup(self):
        for r in self.robots:
            if r.get("subscribed"):
                try:
                    r["asr"].unsubscribe(r["sub"])
                except Exception as e:
                    self.log("Stop error for %s: %s" % (r["name"], e))

    def clear_heard(self, r):
        # Remove the last recognized words so they are not processed twice
        try:
            r["memory"].insertData("WordRecognized", [])
        except Exception:
            pass

    def read_heard(self, r):
        try:
            return r["memory"].getData("WordRecognized")
        except Exception:
            return None

    def pause_asr(self, r, flag):
        try:
            r["asr"].pause(flag)
        except Exception:
            pass

    # ---------- the conversation ----------

    def speak(self, r, text, step=None):
        st = self.state
        with self.speak_lock:
            if self.stop_event.is_set():
                return
            # Another thread may have already said this step while we waited
            if step is not None and r["step"] != step:
                return
            st["speaking"] = True
            # The next robot starts listening already while this one speaks
            st["turn"] = (r["idx"] + 1) % self.n
            self.log("%s: %s" % (r["name"], text))
            self.pause_asr(r, True)      # do not listen to its own voice
            try:
                r["tts"].say(text.encode("utf-8"))
            finally:
                self.pause_asr(r, False)
                self.clear_heard(r)
                if step is not None:
                    r["step"] += 1
                st["speaking"] = False
                st["last_end"] = time.time()

    def listen_loop(self, r):
        cfg = self.cfg
        st = self.state
        while not self.stop_event.is_set():
            step = r["step"]
            if step >= len(r["script"]):
                break
            keyword = norm(r["script"][step]["keyword"])
            reply = r["script"][step]["reply"]
            my_turn = (st["turn"] == r["idx"])

            matched = False
            data = self.read_heard(r)
            if data and len(data) >= 2 and data != r["last"]:
                r["last"] = data
                phrase, conf = to_text(data[0]), float(data[1])
                if my_turn:
                    self.log("%s heard: %s (confidence %.2f)" % (r["name"], phrase, conf))
                    if keyword and keyword in norm(phrase) and conf >= cfg["min_confidence"]:
                        matched = True
                self.clear_heard(r)

            timed_out = (cfg["fallback_timeout"] > 0 and my_turn and not st["speaking"]
                         and time.time() - st["last_end"] > cfg["fallback_timeout"])
            if timed_out and not matched:
                self.log("%s: keyword not heard, answering anyway" % r["name"])

            if matched or timed_out:
                time.sleep(cfg["answer_delay"])   # short pause before answering
                self.speak(r, reply, step)
            time.sleep(0.2)

    def session(self):
        cfg = self.cfg
        for i, r in enumerate(self.robots):
            self.connect(i, r)

        for r in self.robots:
            t = threading.Thread(target=self.listen_loop, args=(r,))
            t.daemon = True
            t.start()

        time.sleep(2)
        first = self.robots[cfg["starter"]]
        self.speak(first, cfg["first_phrase"])   # the first phrase is not a scenario step
        self.log("Dialog is running. Press Stop to end it.")

        while not self.stop_event.is_set():
            # Finished when it is the turn of a robot that has no phrases left
            turn = self.state["turn"]
            if turn is not None and not self.state["speaking"]:
                turn_robot = self.robots[turn]
                if turn_robot["step"] >= len(turn_robot["script"]):
                    self.log("Dialog finished")
                    return
            time.sleep(0.5)
        self.log("Dialog stopped")


class RobotPanel(object):
    # One tab: connection settings + the scenario table of a single robot

    def __init__(self, app, parent, index):
        self.app = app
        self.index = index
        self.frame = ttk.Frame(parent)
        self.vars = {}
        for key in ("name", "ip", "port", "pitch", "speed"):
            self.vars[key] = tk.StringVar()
        self.vars["name"].trace("w", lambda *args: app.on_name_changed())
        self.kw_var = tk.StringVar()
        self.reply_var = tk.StringVar()

        conn = ttk.LabelFrame(self.frame, text="Connection")
        conn.pack(fill="x", padx=6, pady=6)
        fields = [("Name", "name", 14, 0, 0), ("IP address", "ip", 16, 0, 2),
                  ("Port", "port", 7, 0, 4), ("Voice pitch (1-4, 0 = off)", "pitch", 7, 1, 0),
                  ("Voice speed (50-400)", "speed", 7, 1, 2)]
        for label, key, width, row, col in fields:
            ttk.Label(conn, text=label).grid(row=row, column=col, sticky="w", padx=6, pady=4)
            ttk.Entry(conn, textvariable=self.vars[key], width=width).grid(
                row=row, column=col + 1, sticky="w", padx=6, pady=4)
        ttk.Button(conn, text="Test voice", command=lambda: app.test_voice(index)).grid(
            row=1, column=4, columnspan=2, sticky="e", padx=6, pady=4)

        scen = ttk.LabelFrame(self.frame, text="Scenario: when this robot hears the "
                              "keyword, it says the reply (steps run top to bottom)")
        scen.pack(fill="both", expand=True, padx=6, pady=6)
        scen.columnconfigure(0, weight=1)
        scen.rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(scen, columns=("keyword", "reply"), show="headings",
                                 selectmode="browse", height=8)
        self.tree.heading("keyword", text="Keyword (what the robot must hear)")
        self.tree.heading("reply", text="Reply (what the robot says)")
        self.tree.column("keyword", width=260, stretch=False)
        self.tree.column("reply", width=520)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        scroll = ttk.Scrollbar(scen, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns", pady=6, padx=(0, 6))
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        editor = ttk.Frame(scen)
        editor.grid(row=1, column=0, columnspan=2, sticky="we", padx=6, pady=(0, 6))
        editor.columnconfigure(1, weight=1)
        ttk.Label(editor, text="Keyword").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Entry(editor, textvariable=self.kw_var).grid(
            row=0, column=1, sticky="we", padx=6, pady=2)
        ttk.Label(editor, text="Reply").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(editor, textvariable=self.reply_var).grid(
            row=1, column=1, sticky="we", padx=6, pady=2)
        buttons = ttk.Frame(editor)
        buttons.grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        for text, cmd in (("Add step", self.add_step), ("Update selected", self.update_step),
                          ("Delete", self.delete_step), ("Move up", lambda: self.move(-1)),
                          ("Move down", lambda: self.move(1))):
            ttk.Button(buttons, text=text, command=cmd).pack(side="left", padx=(0, 6))

    # ---------- scenario table ----------

    def on_select(self, event=None):
        sel = self.tree.selection()
        if sel:
            kw, reply = self.tree.item(sel[0], "values")
            self.kw_var.set(to_text("%s" % (kw,)))
            self.reply_var.set(to_text("%s" % (reply,)))

    def read_editor(self):
        kw = to_text(self.kw_var.get()).strip()
        reply = to_text(self.reply_var.get()).strip()
        if not kw or not reply:
            tkMessageBox.showerror("Scenario", "Both the keyword and the reply are required")
            return None
        return kw, reply

    def add_step(self):
        pair = self.read_editor()
        if pair:
            self.tree.insert("", "end", values=pair)
            self.kw_var.set("")
            self.reply_var.set("")

    def update_step(self):
        sel = self.tree.selection()
        if not sel:
            tkMessageBox.showinfo("Scenario", "Select a step in the table first")
            return
        pair = self.read_editor()
        if pair:
            self.tree.item(sel[0], values=pair)

    def delete_step(self):
        for item in self.tree.selection():
            self.tree.delete(item)

    def move(self, delta):
        sel = self.tree.selection()
        if not sel:
            return
        index = self.tree.index(sel[0]) + delta
        if 0 <= index < len(self.tree.get_children()):
            self.tree.move(sel[0], "", index)

    def get_script(self):
        script = []
        for item in self.tree.get_children():
            kw, reply = self.tree.item(item, "values")
            script.append({"keyword": to_text("%s" % (kw,)), "reply": to_text("%s" % (reply,))})
        return script

    def set_script(self, script):
        for item in self.tree.get_children():
            self.tree.delete(item)
        for step in script:
            self.tree.insert("", "end", values=(step["keyword"], step["reply"]))

    # ---------- settings ----------

    def name(self):
        return to_text(self.vars["name"].get()).strip()

    def set(self, r):
        for key in ("name", "ip", "port", "pitch", "speed"):
            self.vars[key].set(to_text(r[key]))
        self.set_script(r["script"])

    def read(self, strict):
        label = "Robot %d" % (self.index + 1)
        ip = to_text(self.vars["ip"].get()).strip()
        if strict and not ip:
            raise ValueError("%s: IP address is empty" % label)
        v = self.vars
        return {
            "name": self.name() or label,
            "ip": ip,
            "port": parse_num(v["port"].get(), int, label + " port", 9561, strict),
            "pitch": parse_num(v["pitch"].get(), float, label + " voice pitch", 0.0, strict),
            "speed": parse_num(v["speed"].get(), int, label + " voice speed", 85, strict),
            "script": self.get_script(),
        }


class App(object):

    def __init__(self, root):
        self.root = root
        root.title("NAO Scenario Studio")
        root.geometry("960x700")
        self.out = Queue.Queue()
        self.runner = None
        self.vars = {}
        self.panels = []
        self.updating = True
        self.build()
        self.apply_config(default_config())
        self.load_settings(silent=True)
        self.updating = False
        self.on_count_changed()
        self.poll()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- building the window ----------

    def build(self):
        root = self.root
        bar = ttk.Frame(root)
        bar.pack(side="bottom", fill="x", padx=8, pady=8)
        self.nb = ttk.Notebook(root)
        self.nb.pack(side="top", fill="both", expand=True, padx=8, pady=8)

        tab_dialog = ttk.Frame(self.nb)
        self.nb.add(tab_dialog, text="Dialog")
        for i in range(MAX_ROBOTS):
            panel = RobotPanel(self, self.nb, i)
            self.panels.append(panel)
            self.nb.add(panel.frame, text="Robot %d" % (i + 1))
        self.tab_log = ttk.Frame(self.nb)
        self.nb.add(self.tab_log, text="Log")

        # --- Dialog tab ---
        box = ttk.LabelFrame(tab_dialog, text="General")
        box.pack(fill="x", padx=6, pady=6)
        box.columnconfigure(1, weight=1)

        ttk.Label(box, text="Number of robots").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        self.vars["num_robots"] = tk.StringVar()
        count_box = ttk.Combobox(box, textvariable=self.vars["num_robots"], state="readonly",
                                 width=8, values=[str(i + 1) for i in range(MAX_ROBOTS)])
        count_box.grid(row=0, column=1, sticky="w", padx=6, pady=4)
        count_box.bind("<<ComboboxSelected>>", lambda e: self.on_count_changed())

        ttk.Label(box, text="Who starts").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        self.vars["starter"] = tk.StringVar()
        self.starter_box = ttk.Combobox(box, textvariable=self.vars["starter"],
                                        state="readonly", width=24, values=[])
        self.starter_box.grid(row=1, column=1, sticky="w", padx=6, pady=4)

        rows = [("First phrase (said by the robot that starts)", "first_phrase", 60),
                ("Language (installed on the robots)", "language", 16),
                ("Voice volume (0-1)", "volume", 8),
                ("Min. recognition confidence (0-1)", "min_confidence", 8),
                ("Answer anyway after N seconds (0 = off)", "fallback_timeout", 8),
                ("Pause before answering, seconds", "answer_delay", 8)]
        for i, (label, key, width) in enumerate(rows):
            ttk.Label(box, text=label).grid(row=i + 2, column=0, sticky="w", padx=6, pady=4)
            self.vars[key] = tk.StringVar()
            ttk.Entry(box, textvariable=self.vars[key], width=width).grid(
                row=i + 2, column=1, sticky="w", padx=6, pady=4)

        self.vars["disable_life"] = tk.BooleanVar()
        ttk.Checkbutton(box, text="Turn off Autonomous Life on the robots",
                        variable=self.vars["disable_life"]).grid(
            row=8, column=0, columnspan=2, sticky="w", padx=6, pady=2)
        self.vars["wake_up"] = tk.BooleanVar()
        ttk.Checkbutton(box, text="Wake up the robots (motors on) before the dialog",
                        variable=self.vars["wake_up"]).grid(
            row=9, column=0, columnspan=2, sticky="w", padx=6, pady=2)

        help_text = (
            "How it works: robots take turns in the order Robot 1, Robot 2, ... "
            "The robot that starts says the first phrase. Then the next robot waits "
            "until it hears the keyword of its first step and says the reply of that step. "
            "After that the next robot answers, and so on. Every keyword should appear "
            "in the phrase that the previous robot says (use \"Check scenario\"). "
            "The dialog ends when it is the turn of a robot that has no steps left.\n\n"
            "With 1 robot it listens to a person instead of another robot: set "
            "\"Answer anyway\" to 0 so it waits for the keyword.")
        ttk.Label(tab_dialog, text=help_text, wraplength=860, justify="left").pack(
            fill="x", padx=12, pady=8)

        # --- Log tab ---
        self.log_box = ScrolledText(self.tab_log, wrap="word", state="disabled", height=20)
        self.log_box.pack(fill="both", expand=True, padx=6, pady=6)
        ttk.Button(self.tab_log, text="Clear log", command=self.clear_log).pack(
            anchor="e", padx=6, pady=(0, 6))

        # --- Button bar ---
        self.start_btn = ttk.Button(bar, text="Start", command=self.start)
        self.start_btn.pack(side="left", padx=4)
        self.stop_btn = ttk.Button(bar, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4)
        ttk.Button(bar, text="Check scenario", command=self.check_clicked).pack(
            side="left", padx=(20, 4))
        ttk.Button(bar, text="Save settings", command=self.save_clicked).pack(
            side="left", padx=4)
        ttk.Button(bar, text="Load settings", command=self.load_clicked).pack(
            side="left", padx=4)
        ttk.Button(bar, text="Defaults", command=self.reset_defaults).pack(
            side="left", padx=4)
        self.status = tk.StringVar(value="Ready")
        ttk.Label(bar, textvariable=self.status).pack(side="right", padx=8)

    # ---------- number of robots, tab titles ----------

    def count(self):
        try:
            n = int(self.vars["num_robots"].get())
        except ValueError:
            n = 2
        return max(1, min(MAX_ROBOTS, n))

    def on_count_changed(self):
        n = self.count()
        for i, panel in enumerate(self.panels):
            self.nb.tab(panel.frame, state="normal" if i < n else "hidden")
        self.update_titles()

    def on_name_changed(self):
        if not self.updating:
            self.update_titles()

    def update_titles(self):
        n = self.count()
        names = []
        for i, panel in enumerate(self.panels):
            name = panel.name() or "Robot %d" % (i + 1)
            names.append(name)
            self.nb.tab(panel.frame, text="%d: %s" % (i + 1, name))
        # Refresh the list of robots that can start the dialog
        try:
            current = int(to_text(self.vars["starter"].get()).split(":")[0]) - 1
        except ValueError:
            current = 0
        current = max(0, min(n - 1, current))
        values = ["%d: %s" % (i + 1, names[i]) for i in range(n)]
        self.starter_box["values"] = values
        self.vars["starter"].set(values[current])

    # ---------- reading and writing settings ----------

    def apply_config(self, cfg):
        was_updating = self.updating
        self.updating = True
        merged = default_config()
        for k, v in cfg.items():
            if k != "robots":
                merged[k] = v
        saved = cfg.get("robots", [])
        for i in range(MAX_ROBOTS):
            if i < len(saved):
                merged["robots"][i].update(saved[i])
            self.panels[i].set(merged["robots"][i])

        self.vars["num_robots"].set(str(merged["num_robots"]))
        for key in ("first_phrase", "language", "volume", "min_confidence",
                    "fallback_timeout", "answer_delay"):
            self.vars[key].set(to_text(merged[key]))
        self.vars["disable_life"].set(bool(merged["disable_life"]))
        self.vars["wake_up"].set(bool(merged["wake_up"]))
        self.vars["starter"].set("%d:" % (int(merged["starter"]) + 1))
        self.updating = was_updating
        self.on_count_changed()

    def read_config(self):
        v = self.vars

        def text(key):
            return to_text(v[key].get()).strip()

        n = self.count()
        robots = [panel.read(i < n) for i, panel in enumerate(self.panels)]
        names = [r["name"].lower() for r in robots[:n]]
        if len(set(names)) != len(names):
            raise ValueError("The robots must have different names")

        try:
            starter = int(text("starter").split(":")[0]) - 1
        except ValueError:
            starter = 0
        starter = max(0, min(n - 1, starter))

        return {
            "num_robots": n,
            "robots": robots,
            "starter": starter,
            "first_phrase": text("first_phrase"),
            "language": text("language") or "English",
            "volume": parse_num(text("volume"), float, "Voice volume", 0.9, True),
            "min_confidence": parse_num(text("min_confidence"), float,
                                        "Min. recognition confidence", 0.35, True),
            "fallback_timeout": parse_num(text("fallback_timeout"), float,
                                          "Answer anyway", 12.0, True),
            "answer_delay": parse_num(text("answer_delay"), float,
                                      "Pause before answering", 1.0, True),
            "disable_life": bool(v["disable_life"].get()),
            "wake_up": bool(v["wake_up"].get()),
        }

    def save_settings(self, cfg):
        with open(SETTINGS_FILE, "w") as f:
            json.dump(cfg, f, indent=2)

    def save_clicked(self):
        try:
            self.save_settings(self.read_config())
            self.log("Settings saved to %s" % SETTINGS_FILE)
        except Exception as e:
            tkMessageBox.showerror("Cannot save", str(e))

    def load_settings(self, silent=False):
        if not os.path.exists(SETTINGS_FILE):
            if not silent:
                self.log("No saved settings found")
            return
        try:
            with open(SETTINGS_FILE, "r") as f:
                self.apply_config(json.load(f))
            if not silent:
                self.log("Settings loaded")
        except Exception as e:
            self.log("Could not load settings: %s" % e)

    def load_clicked(self):
        self.load_settings(silent=False)

    def reset_defaults(self):
        self.apply_config(default_config())
        self.log("Default settings restored (not saved yet)")

    # ---------- log and background messages ----------

    def log(self, text):
        self.log_box.config(state="normal")
        self.log_box.insert("end", "%s  %s\n" % (time.strftime("%H:%M:%S"), to_text(text)))
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def clear_log(self):
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")

    def poll(self):
        # Messages from background threads are handled here, in the window thread
        try:
            while True:
                kind, data = self.out.get_nowait()
                if kind == "log":
                    self.log(data)
                elif kind == "done":
                    self.on_done()
        except Queue.Empty:
            pass
        self.root.after(100, self.poll)

    # ---------- actions ----------

    def check_clicked(self):
        try:
            cfg = self.read_config()
        except ValueError as e:
            tkMessageBox.showerror("Check the settings", str(e))
            return
        problems, total = check_scenario(cfg)
        if problems:
            tkMessageBox.showwarning("Scenario check", "\n".join(problems))
        else:
            tkMessageBox.showinfo("Scenario check",
                                  "The scenario is consistent: %d phrases in total." % total)

    def start(self):
        if self.runner is not None and self.runner.is_alive():
            return
        try:
            cfg = self.read_config()
        except ValueError as e:
            tkMessageBox.showerror("Check the settings", str(e))
            return
        if not cfg["first_phrase"]:
            tkMessageBox.showerror("Check the settings", "The first phrase is empty")
            return
        try:
            self.save_settings(cfg)
        except Exception as e:
            self.log("Could not save settings: %s" % e)

        problems, total = check_scenario(cfg)
        for p in problems:
            self.log("WARNING: " + p)

        self.nb.select(self.tab_log)
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.status.set("Running...")
        self.runner = ScenarioRunner(cfg, self.out)
        self.runner.start()

    def stop(self):
        if self.runner is not None and self.runner.is_alive():
            self.runner.stop()
            self.stop_btn.config(state="disabled")
            self.status.set("Stopping...")

    def on_done(self):
        self.runner = None
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        self.status.set("Ready")

    def test_voice(self, index):
        try:
            cfg = self.read_config()
            r = self.panels[index].read(True)
        except ValueError as e:
            tkMessageBox.showerror("Check the settings", str(e))
            return
        out = self.out

        def work():
            try:
                tts = ALProxy("ALTextToSpeech", str(r["ip"]), int(r["port"]))
                setup_voice(tts, cfg["language"], cfg["volume"], r["speed"], r["pitch"])
                tts.say(("Hello, my name is %s." % r["name"]).encode("utf-8"))
                out.put(("log", "Voice test OK for %s" % r["name"]))
            except Exception as e:
                out.put(("log", "Voice test failed for %s: %s" % (r["name"], e)))

        t = threading.Thread(target=work)
        t.daemon = True
        t.start()

    def on_close(self):
        if self.runner is not None and self.runner.is_alive():
            self.runner.stop()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()