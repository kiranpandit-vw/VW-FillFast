"""VW_FillFast | Windows SAP material automation. Run python vw_fillfast.py."""
import csv
import json
import ctypes
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from logging.handlers import QueueHandler
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from PIL import Image, ImageTk

import main as core


SETTINGS_FILE = core.BASE_DIR / "control_panel_settings.json"
MAX_LOG_RECORDS = 20000
LEVELS = ("ALL", "DEBUG", "INFO", "WARNING", "ERROR")
HOTKEY_PAUSE, HOTKEY_STOP = 1, 2
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
WM_HOTKEY = 0x0312
BG="#090f1d"
PANEL="#111c30"
DEEP="#0b1426"
EDGE="#253552"
ACCENT="#6253d8"
CYAN="#4ce4ce"
WHITE="#f1f5ff"
MUTED="#a5b4d1"
LEVEL_COLORS={"DEBUG":MUTED,"INFO":WHITE,"WARNING":"#ffd176","ERROR":"#ff8d9e","CRITICAL":"#ff8d9e"}
STATUS_TAGS={"running":"#344685","error":"#582639","success":"#13463f","failed":"#532f29","stopped":"#363e50","partial":"#233e68"}


def status_tag(status):
    text = status.casefold()
    if text.startswith("running"):
        return "running"
    if "review save " in text or text.startswith(("error","stopped ")):
        return "error"
    if text in (core.MM02_DONE_STATUS.casefold(),core.CA01_DONE_STATUS.casefold(),core.CS01_DONE_STATUS.casefold(),core.MMSC_DONE_STATUS.casefold()) or text in ("created", "classification entered"):
        return "success"
    if text == core.MM01_DONE_STATUS.casefold() or text.startswith("basic data") or text.startswith("reached"):
        return "partial"
    if text.startswith("failed"):
        return "failed"
    if text.startswith("stopped"):
        return "stopped"
    return ""


class ControlPanel(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("VW_FillFast")
        self.geometry(f"{min(1360,self.winfo_screenwidth()-24)}x{min(860,self.winfo_screenheight()-85)}")
        self.configure(bg=BG)
        self.minsize(920, 590)

        self.queue = queue.Queue()
        self.records = []
        self.worker = None
        self.run_started = None
        self.latest_screen = None
        self.latest_screen_at = 0.0
        self.preview_photo = None
        self.state = "idle"

        self._build_variables()
        self._load_settings()
        self._build_ui()
        self._build_mini_bar()
        self._attach_logging()
        if sys.platform=="win32":
            self._start_hotkeys()
        core.EVENTS.subscribe(self._on_event)

        self._load_csv_table()
        self.after(100, self._drain_queue)
        self.after(500, self._poll_environment)
        self.after(250, self._tick)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ setup
    def _build_variables(self):
        self.var_csv = tk.StringVar(value=str(core.CSV_FILE))
        self.var_industry = tk.StringVar(value=core.INDUSTRY_SECTOR)
        self.var_material_type = tk.StringVar(value=core.MATERIAL_TYPE)
        self.var_plant = tk.StringVar(value=core.PLANT)
        self.var_mrp_status = tk.StringVar(value=core.MRP_STATUS)
        self.var_run_mm01 = tk.BooleanVar(value=True)
        self.var_run_mmsc = tk.BooleanVar(value=True)
        self.var_run_cs01 = tk.BooleanVar(value=True)
        self.var_run_mm02 = tk.BooleanVar(value=False)
        self.var_run_ca01 = tk.BooleanVar(value=False)
        self.var_ca01_status = tk.StringVar(value="4")
        self.var_setup = tk.BooleanVar(value=False)
        self.var_ca01_reference = tk.StringVar(value=core.CA01_REFERENCE)
        self.var_rows_per_page = tk.IntVar(value=10)
        self.var_class_next = tk.StringVar(value="")
        self.var_first_row = tk.IntVar(value=core.FIRST_DATA_ROW)
        self.var_last_row = tk.IntVar(value=0)
        self.var_timeout = tk.IntVar(value=int(core.SCREEN_TIMEOUT))
        self.var_stop_after_success = tk.BooleanVar(value=False)
        self.var_skip_done = tk.BooleanVar(value=False)
        self.var_save_screens = tk.BooleanVar(value=False)
        self.var_level = tk.StringVar(value="INFO")
        self.var_search = tk.StringVar()
        self.var_autoscroll = tk.BooleanVar(value=True)
        self.var_state = tk.StringVar(value="Idle")
        self.var_sap = tk.StringVar(value="SAP window: checking...")
        self.var_tesseract = tk.StringVar(value="Tesseract: checking...")
        self.var_elapsed = tk.StringVar(value="Elapsed 00:00")
        self.var_progress_text = tk.StringVar(value="0 / 0")
        self.var_step = tk.StringVar(value="-")
        self.var_log_file = tk.StringVar(value="Log file: -")
        self.var_preview_time = tk.StringVar(value="No screen captured yet")
        self.var_sap_session = tk.StringVar(value="")
        self._pending_locations = None
        self.var_elapsed.set("00:00:00")
        self.var_current=tk.StringVar(value="CURRENT STEP")
        self.var_step.set("Choose a CSV and the transactions to run")
        self.var_continue=tk.BooleanVar(value=False)
        self.var_policy=tk.StringVar(value="Stop the batch on error")
        self.var_continue.trace_add("write",lambda *_:self.var_policy.set("Log error and skip remaining steps" if self.var_continue.get() else "Stop the batch on error"))
        self.var_summary=tk.StringVar(value="Ready")
        self.failures={}
        self.var_ok=tk.StringVar(value="0")
        self.var_bad=tk.StringVar(value="0")
        self.var_left=tk.StringVar(value="0")
        self._closing=False

    def _build_ui(self):
        self.configure(bg=BG)
        self.option_add("*Font",("Segoe UI",10))
        self.option_add("*TCombobox*Listbox.background",PANEL)
        self.option_add("*TCombobox*Listbox.foreground",WHITE)
        self.option_add("*TCombobox*Listbox.selectBackground",ACCENT)
        style=ttk.Style(self)
        style.theme_use("clam")
        style.configure(".",font=("Segoe UI",10),background=PANEL,foreground=WHITE,
                        bordercolor=EDGE,lightcolor=EDGE,darkcolor=EDGE,focuscolor=CYAN)
        style.configure("TButton",padding=(10,6),background=EDGE,borderwidth=0)
        style.map("TButton",background=[("active","#344869")],foreground=[("disabled",MUTED)])
        for widget in ("TEntry","TSpinbox","TCombobox"):
            style.configure(widget,fieldbackground=DEEP,foreground=WHITE,insertcolor=WHITE,
                            arrowcolor=CYAN,padding=5,selectbackground=ACCENT)
            style.map(widget,fieldbackground=[("readonly",DEEP)],foreground=[("readonly",WHITE)],
                      bordercolor=[("focus",CYAN)])
        style.configure("TCheckbutton",background=PANEL,indicatorbackground=DEEP,indicatorforeground=BG,
                        indicatormargin=(0,2,8,2),padding=(0,3))
        style.map("TCheckbutton",background=[("active",PANEL)],foreground=[("active",CYAN)],
                  indicatorbackground=[("selected",CYAN),("active",EDGE)])
        style.configure("TNotebook",background=BG,borderwidth=0,tabmargins=0)
        style.configure("TNotebook.Tab",padding=(17,8),background=BG,foreground=MUTED,borderwidth=0)
        style.map("TNotebook.Tab",background=[("selected",EDGE),("active",PANEL)],
                  foreground=[("selected",CYAN),("active",WHITE)])
        style.configure("Treeview",background=DEEP,fieldbackground=DEEP,rowheight=30,borderwidth=0)
        style.map("Treeview",background=[("selected",ACCENT)],foreground=[("selected","white")])
        style.configure("Treeview.Heading",background=EDGE,foreground=WHITE,padding=(5,7),borderwidth=0)
        style.map("Treeview.Heading",background=[("active",ACCENT)])
        style.configure("Horizontal.TProgressbar",troughcolor=DEEP,background=CYAN,borderwidth=0,
                        lightcolor=CYAN,darkcolor=CYAN,thickness=6)
        for axis in ("Vertical","Horizontal"):
            style.configure(axis+".TScrollbar",troughcolor=DEEP,background=EDGE,arrowcolor=MUTED)
        head=tk.Frame(self,bg=PANEL,padx=18,pady=9)
        head.pack(fill="x")
        self._mark(head)
        self._label(head,"VW_FillFast",18,WHITE,True).pack(side="left",padx=(10,18))
        self._label(head,"SAP   /   MATERIAL AUTOMATION",9,MUTED,True).pack(side="left")
        self.lbl_state=self._label(head,self.var_state,10,CYAN,True)
        self.lbl_state.pack(side="right",padx=(18,6))
        self._label(head,self.var_elapsed,14,WHITE,True).pack(side="right")
        foot=tk.Frame(self,bg=BG,padx=18,pady=6)
        foot.pack(side="bottom",fill="x")
        self._label(foot,"-By Kiran Pandit",10,CYAN,True).pack(side="right")
        self._label(foot,self.var_sap,9,MUTED).pack(side="left")
        self._label(foot,self.var_tesseract,9,MUTED).pack(side="left",padx=18)
        self._label(foot,"Ctrl+Alt+P  Pause / Resume      Ctrl+Alt+S  Stop",9,MUTED).pack(side="left")
        controls=tk.Frame(self,bg=PANEL,padx=14,pady=10)
        controls.pack(side="bottom",fill="x",padx=16)
        self.btn_start=self._button(controls,"▶   Start batch",self._start,CYAN,BG)
        self.btn_pause=self._button(controls,"Pause",self._toggle_pause,EDGE,WHITE)
        self.btn_stop=self._button(controls,"Stop",self._stop,"#50233d","#ffabb7")
        for b in (self.btn_start,self.btn_pause,self.btn_stop):
            b.pack(side="left",padx=(0,8))
        self.btn_pause.configure(state="disabled")
        self.btn_stop.configure(state="disabled")
        self._button(controls,"Logs folder",lambda:self._open_path(core.LOG_DIR)).pack(side="right")
        self._button(controls,"Screenshot",self._screenshot_now).pack(side="right",padx=8)
        self._label(controls,self.var_summary,10,MUTED).pack(side="left",padx=8)
        self.tabs=ttk.Notebook(self)
        self.tabs.pack(fill="both",expand=True,padx=16,pady=(8,10))
        dashboard=tk.Frame(self.tabs,bg=BG)
        table_frame=tk.Frame(self.tabs,bg=PANEL,padx=12,pady=12)
        log_frame=ttk.Frame(self.tabs,padding=12)
        config=tk.Frame(self.tabs,bg=PANEL,padx=18,pady=12)
        for widget,title in ((dashboard,"Overview"),(table_frame,"Materials"),(log_frame,"Activity log"),(config,"SAP settings")):
            self.tabs.add(widget,text=title)
        dashboard.columnconfigure(1,weight=1)
        dashboard.rowconfigure(1,weight=1)
        source=tk.Frame(dashboard,bg=PANEL,padx=14,pady=9)
        source.grid(row=0,column=0,columnspan=2,sticky="ew",pady=(8,10))
        self._label(source,"Source CSV",10,WHITE,True).pack(side="left",padx=(0,12))
        for title,action in (("Open",lambda:self._open_path(self.var_csv.get())),("Reload",self._load_csv_table),("Browse",self._browse_csv)):
            self._button(source,title,action).pack(side="right",padx=(6,0))
        ttk.Entry(source,textvariable=self.var_csv,width=18).pack(side="left",fill="x",expand=True)
        side=tk.Frame(dashboard,bg=PANEL)
        side.grid(row=1,column=0,sticky="nsew",padx=(0,10))
        railview=tk.Canvas(side,bg=PANEL,bd=0,highlightthickness=0,width=320,height=1)
        scrollbar=ttk.Scrollbar(side,orient="vertical",command=railview.yview)
        railview.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right",fill="y")
        railview.pack(side="left",fill="both",expand=True)
        rail=tk.Frame(railview,bg=PANEL,padx=15,pady=10)
        window=railview.create_window(0,0,anchor="nw",window=rail)
        def fit_rail(event):
            width=max(292,rail.winfo_reqwidth())
            railview.configure(width=width,scrollregion=(0,0,width,max(event.height,railview.winfo_height())))
        rail.bind("<Configure>",fit_rail)
        railview.bind("<Configure>",lambda e:railview.itemconfigure(window,width=e.width))
        self._label(rail,"Transaction sequence",12,WHITE,True).pack(anchor="w")
        # Reserved for the first-run defult.py workflow. No SAP action yet.
        self.setup_button=ttk.Checkbutton(rail,text="SAP CHECK AND SETUP",
                                          variable=self.var_setup,state="disabled")
        self.setup_button.pack(anchor="w",pady=(2,1))
        for i,(key,label) in enumerate([("mm01","Create material"),("mmsc","Storage locations"),("cs01","Material BOM"),("ca01","Create routing"),("mm02","MRP 4 · Save E001")],1):
            line=tk.Frame(rail,bg=PANEL)
            line.pack(fill="x",pady=1)
            ttk.Checkbutton(line,text=f"{key.upper()}    {label}",variable=getattr(self,"var_run_"+key)).pack(side="left")
            self._label(line,"LMNOPQ"[i],9,MUTED,True).pack(side="right",padx=(18,2))
        tk.Frame(rail,bg=EDGE,height=1).pack(fill="x",pady=8)
        self._label(rail,"CSV row range",11,WHITE,True).pack(anchor="w")
        rng=tk.Frame(rail,bg=PANEL)
        rng.pack(fill="x",pady=5)
        for title,var,lo in (("From",self.var_first_row,core.FIRST_DATA_ROW),("To",self.var_last_row,0)):
            self._label(rng,title,9,MUTED).pack(side="left",padx=(0,5))
            ttk.Spinbox(rng,from_=lo,to=10000000,width=6,textvariable=var).pack(side="left",padx=(0,12))
        self._label(rail,"To 0 includes every remaining row.",9,MUTED).pack(anchor="w")
        tk.Frame(rail,bg=EDGE,height=1).pack(fill="x",pady=8)
        self._label(rail,"On material error",11,WHITE,True).pack(anchor="w")
        ttk.Checkbutton(rail,text="Continue to next material",variable=self.var_continue).pack(anchor="w")
        self._label(rail,self.var_policy,9,CYAN).pack(anchor="w")
        ttk.Checkbutton(rail,text="Stop after first success",variable=self.var_stop_after_success).pack(anchor="w",pady=(4,0))
        ttk.Checkbutton(rail,text="Skip rows with a comment in L",variable=self.var_skip_done).pack(anchor="w")
        for child in [rail,*rail.winfo_children()]:
            child.bind("<MouseWheel>",lambda e:railview.yview_scroll(-1 if e.delta>0 else 1,"units"))
        main=tk.Frame(dashboard,bg=BG)
        main.grid(row=1,column=1,sticky="nsew")
        stats=tk.Frame(main,bg=BG)
        stats.pack(fill="x")
        for n,(title,value,color) in enumerate([("PROGRESS",self.var_progress_text,WHITE),("COMPLETED",self.var_ok,CYAN),("FAILED",self.var_bad,"#ff92a7"),("REMAINING",self.var_left,"#bbacff")]):
            stats.columnconfigure(n,weight=1,uniform="stats")
            card=tk.Frame(stats,bg=PANEL,padx=14,pady=8)
            card.grid(row=0,column=n,sticky="nsew",padx=(0,8 if n<3 else 0))
            self._label(card,title,8,MUTED,True).pack(anchor="w")
            self._label(card,value,17,color,True).pack(anchor="w")
        cur=tk.Frame(main,bg=PANEL,padx=14,pady=9)
        cur.pack(fill="x",pady=9)
        self._label(cur,self.var_current,10,CYAN,True).pack(anchor="w")
        step=self._label(cur,self.var_step,11,WHITE,True)
        step.configure(anchor="w",width=1)
        step.pack(fill="x",pady=(3,8))
        self.progress=ttk.Progressbar(cur,mode="determinate")
        self.progress.pack(fill="x")
        live=tk.Frame(main,bg=PANEL,padx=12,pady=9)
        live.pack(fill="both",expand=True)
        cap=tk.Frame(live,bg=PANEL)
        cap.pack(fill="x",pady=(0,6))
        self._label(cap,"Live SAP screen",11,WHITE,True).pack(side="left")
        self._label(cap,"Hover to enlarge",9,CYAN).pack(side="right")
        self._label(cap,self.var_preview_time,9,MUTED).pack(side="right",padx=12)
        view=tk.Frame(live,bg=DEEP)
        view.pack(fill="both",expand=True)
        self.preview=tk.Label(view,text="Waiting for the first SAP capture",fg=MUTED,bg=DEEP,cursor="crosshair")
        self.preview.place(relwidth=1,relheight=1)
        self.preview.bind("<Enter>",self._zoom_start)
        self.preview.bind("<Leave>",self._zoom_end)
        self.preview.bind("<Configure>",lambda e:setattr(self,"_shown_at",0))
        self._settings_page(config)
        errors=tk.Frame(self.tabs,bg=PANEL,padx=12,pady=12)
        self.tabs.add(errors,text="Errors (0)")
        self.errors_page=errors
        toolbar=tk.Frame(errors,bg=PANEL)
        toolbar.pack(fill="x",pady=(0,8))
        self._label(toolbar,"Latest batch",12,WHITE,True).pack(side="left")
        self._button(toolbar,"Open screenshot",self._open_failure).pack(side="right")
        self._button(toolbar,"Use failed row",self._use_failure).pack(side="right",padx=8)
        self.errors=ttk.Treeview(errors,columns=("row","material","step","message"),show="headings",height=5)
        for col,w in (("row",65),("material",160),("step",110),("message",500)):
            self.errors.heading(col,text=col.capitalize())
            self.errors.column(col,width=w,stretch=col=="message",anchor="w")
        self.errors.bind("<Double-1>",lambda e:self._open_failure())
        sy=ttk.Scrollbar(errors,command=self.errors.yview)
        self.errors.configure(yscrollcommand=sy.set)
        sy.pack(side="right",fill="y")
        self.errors.pack(fill="both",expand=True)
        bar=tk.Frame(table_frame,bg=PANEL)
        bar.pack(fill="x",pady=(0,10))
        self._label(bar,"Material queue",12,WHITE,True).pack(side="left")
        self._button(bar,"Reload",self._load_csv_table).pack(side="right")
        self._button(bar,"Use selected row range",self._use_rows).pack(side="right",padx=8)
        self._label(bar,"Select rows to set From and To",9,MUTED).pack(side="right",padx=8)
        columns = ("row", "material", "description", "gross", "net", "unit", "reference", "level3", "level4", "status", "mm01","mmsc","cs01","ca01","mm02")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", height=10)
        headings = {
            "row": ("Row", 50), "material": ("Material (A)", 110), "description": ("Description (B)", 150),
            "gross": ("Gross (C)", 70), "net": ("Net (D)", 70), "unit": ("Unit (E)", 55),
            "reference": ("Reference (H)", 140), "level3": ("Level 3 (J)", 75), "level4": ("Level 4 (I)", 100),
            "status": ("Comment (L)", 300), "mm01":("MM01 (M)",110),"mmsc":("MMSC (N)",110),"cs01":("CS01 (O)",110),"ca01":("CA01 (P)",110),"mm02":("MM02 (Q)",110),
        }
        for key, (text, width) in headings.items():
            self.table.heading(key, text=text)
            self.table.column(key, width=width, anchor="w", stretch=key in ("description", "status"))
        for tag, color in STATUS_TAGS.items():
            self.table.tag_configure(tag, background=color)
        scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        xscroll=ttk.Scrollbar(table_frame,orient="horizontal",command=self.table.xview)
        self.table.configure(xscrollcommand=xscroll.set)
        xscroll.pack(side="bottom",fill="x")
        self.table.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")

        self.table.configure(displaycolumns=("row","material","status","mm01","mmsc","cs01","ca01","mm02","description","gross","net","unit","reference","level3","level4"))
        actions=ttk.Frame(log_frame)
        actions.pack(fill="x",pady=(0,8))
        self._button(actions,"Export log",self._export_log).pack(side="right")
        self._button(actions,"Clear view",self._clear_log).pack(side="right",padx=6)
        ttk.Label(actions,textvariable=self.var_log_file,foreground=MUTED,width=24).pack(side="left",fill="x",expand=True)
        toolbar = ttk.Frame(log_frame)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="Level").pack(side="left")
        level_box = ttk.Combobox(toolbar, values=LEVELS, textvariable=self.var_level, width=9, state="readonly")
        level_box.pack(side="left", padx=4)
        level_box.bind("<<ComboboxSelected>>", lambda _e: self._render_log())
        ttk.Label(toolbar, text="Search").pack(side="left", padx=(12, 0))
        search = ttk.Entry(toolbar, textvariable=self.var_search, width=30)
        search.pack(side="left", padx=4)
        search.bind("<KeyRelease>", lambda _e: self._render_log())
        ttk.Checkbutton(toolbar, text="Auto-scroll", variable=self.var_autoscroll).pack(side="left", padx=12)
        self.var_log_count = tk.StringVar(value="0 records")
        ttk.Label(toolbar, textvariable=self.var_log_count, foreground=MUTED).pack(side="right")

        self.log = tk.Text(log_frame, wrap="none", font=("Consolas", 9), state="disabled", height=8,bg=DEEP,fg=WHITE,relief="flat",padx=8,pady=6)
        log_scroll_y = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        log_scroll_x = ttk.Scrollbar(log_frame, orient="horizontal", command=self.log.xview)
        self.log.configure(yscrollcommand=log_scroll_y.set, xscrollcommand=log_scroll_x.set)
        log_scroll_y.pack(side="right", fill="y")
        log_scroll_x.pack(side="bottom", fill="x")
        self.log.pack(fill="both", expand=True)
        for level, color in LEVEL_COLORS.items():
            self.log.tag_configure(level, foreground=color)
        self.log.tag_configure("match", background="#744e26")



    def _settings_page(self,parent):
        parent.columnconfigure(1,weight=1)
        parent.columnconfigure(3,weight=1)
        self._label(parent,"SAP connection",12,CYAN,True).grid(row=0,column=0,sticky="w")
        self.session_box=ttk.Combobox(parent,textvariable=self.var_sap_session,state="readonly")
        self.session_box.grid(row=0,column=1,columnspan=3,sticky="ew",pady=6)
        for i,(title,var) in enumerate([("Industry",self.var_industry),("Material type",self.var_material_type),("Plant",self.var_plant),("MRP status",self.var_mrp_status),("CA01 reference",self.var_ca01_reference),("Classification next",self.var_class_next),("Timeout (seconds)",self.var_timeout),("Locations per page",self.var_rows_per_page)]):
            r,col=1+i//2,2*(i%2)
            self._label(parent,title,10,MUTED).grid(row=r,column=col,sticky="w",padx=(12 if col else 0,10))
            ttk.Entry(parent,textvariable=var,width=18).grid(row=r,column=col+1,sticky="ew",pady=6)
        self._label(parent,"CA01 Overall Status",10,MUTED).grid(row=5,column=0,sticky="w")
        status=tk.Frame(parent,bg=PANEL)
        status.grid(row=5,column=1,sticky="ew",pady=5)
        ttk.Entry(status,textvariable=self.var_ca01_status,width=8,state="readonly").pack(side="left")
        self._button(status,"Edit",self._edit_status,ACCENT).pack(side="left",padx=8)
        self._label(parent,"Storage locations",11,WHITE,True).grid(row=6,column=0,sticky="nw",pady=10)
        self.locations_text=tk.Text(parent,width=16,height=8,bg=DEEP,fg=WHITE,insertbackground=CYAN,relief="flat",padx=10,pady=6,font=("Consolas",10))
        self.locations_text.grid(row=6,column=1,sticky="nsew",pady=8)
        self.locations_text.insert("1.0","\n".join(self._pending_locations if self._pending_locations is not None else core.DEFAULT_LOCATIONS))
        parent.rowconfigure(6,weight=1)
        sb=ttk.Scrollbar(parent,command=self.locations_text.yview)
        sb.grid(row=6,column=1,sticky="nse",pady=8)
        self.locations_text.configure(yscrollcommand=sb.set)
        opts=tk.Frame(parent,bg=PANEL)
        opts.grid(row=6,column=2,columnspan=2,sticky="nw",padx=14,pady=6)
        ttk.Checkbutton(opts,text="Save all screen captures",variable=self.var_save_screens).pack(anchor="w")
        self._label(opts,"Error screenshots are always saved in logs.",9,MUTED).pack(anchor="w")
        self._label(opts,"Use one location per line. Leave Classification next blank\nfor the second toolbar icon.",9,MUTED).pack(anchor="w",pady=10)
        self._button(opts,"Save settings",self._save_form,ACCENT).pack(anchor="w")

    def _edit_status(self):
        value=simpledialog.askstring("CA01 Overall Status","Enter the routing status code (1 to 3 letters or digits).",
                                     initialvalue=self.var_ca01_status.get(),parent=self)
        if value is None:
            return
        value=value.strip().upper()
        if not (value.isascii() and value.isalnum() and 1<=len(value)<=3):
            messagebox.showerror("Invalid Overall Status","Use 1 to 3 letters or digits.",parent=self)
            return
        self.var_ca01_status.set(value)
        self._save_form()

    def _open_failure(self):
        selected=self.errors.selection()
        if selected:
            path=self.failures[selected[0]]["path"]
            if path:
                self._open_path(path)
            else:
                messagebox.showwarning("Screenshot","No image was captured. Check the activity log.")

    def _use_failure(self):
        selected=self.errors.selection()
        if selected:
            number=int(selected[0])
            self.var_first_row.set(number)
            self.var_last_row.set(number)
            self.var_skip_done.set(False)
            self.tabs.select(0)

    def _use_rows(self):
        numbers=sorted(map(int,self.table.selection()))
        if numbers:
            self.var_first_row.set(numbers[0])
            self.var_last_row.set(numbers[-1])
            self.tabs.select(0)

    def _label(self,parent,text,size=10,color=WHITE,bold=False):
        kw={"textvariable":text} if isinstance(text,tk.Variable) else {"text":text}
        return tk.Label(parent,bg=parent.cget("bg"),fg=color,font=("Segoe UI",size,"bold" if bold else "normal"),justify="left",**kw)

    def _button(self,parent,text,fn,bg=EDGE,fg=WHITE):
        b=tk.Button(parent,text=text,command=fn,bg=bg,fg=fg,relief="flat",bd=0,highlightthickness=0,
                    activebackground="#425a82",activeforeground=WHITE,disabledforeground="#7886a1",
                    padx=12,pady=5,font=("Segoe UI",10,"bold"),cursor="hand2")
        b.bind("<Enter>",lambda e:b.configure(bg="#425a82" if fg!=BG else "#82ffe7"))
        b.bind("<Leave>",lambda e:b.configure(bg=bg))
        return b

    def _mark(self,parent):
        icon=tk.Canvas(parent,width=46,height=42,bg=PANEL,highlightthickness=0)
        icon.pack(side="left")
        pts=[(3,20),(13,5),(32,5),(43,20),(32,37),(13,37),(23,20)]
        for a,b in [(0,1),(1,2),(2,3),(3,4),(4,5),(5,0),(1,6),(6,4),(6,2),(6,5)]:
            icon.create_line(*pts[a],*pts[b],fill="#7969f6" if a%2 else CYAN,width=2)
        for x,y in pts:
            icon.create_oval(x-3,y-3,x+3,y+3,fill=CYAN,outline=PANEL)

    def _attach_logging(self):
        handler = QueueHandler(self.queue)
        handler.setLevel(logging.DEBUG)
        core.logger.addHandler(handler)
        core.logger.setLevel(logging.DEBUG)

    def _build_mini_bar(self):
        bar=self.mini_bar=tk.Toplevel(self)
        bar.withdraw()
        bar.overrideredirect(True)
        bar.attributes("-topmost",True)
        bar.configure(bg=CYAN)
        shell=tk.Frame(bar,bg=PANEL,padx=9,pady=5)
        shell.pack(padx=1,pady=1)
        line=tk.Frame(shell,bg=PANEL)
        line.pack(fill="x")
        self.var_mini=tk.StringVar(value="Running")
        self._label(line,self.var_mini,10,CYAN,True).pack(side="left")
        self.mini_stop=self._button(line,"Stop",self._stop,"#73334c",WHITE)
        self.mini_stop.pack(side="right")
        self.mini_pause=self._button(line,"Pause",self._toggle_pause,ACCENT)
        self.mini_pause.pack(side="right",padx=6)
        self.mini_pause.configure(width=7,pady=2)
        self.mini_stop.configure(pady=2)
        self.overlay_step=tk.StringVar()
        self._label(shell,self.overlay_step,9,WHITE).pack(anchor="w",pady=(3,0))
        self.overlay_detail=self._label(shell,self.var_step,9,MUTED)
        self.overlay_detail.configure(width=52,anchor="w")
        self.overlay_detail.pack(anchor="w")
        self.overlay_detail.bind("<Enter>",self._zoom_start)
        self.overlay_detail.bind("<Leave>",self._zoom_end)
        self.overlay_step.set("VW_FillFast   ·   Preparing")
        self.mini_preview=tk.Label(shell,bg=DEEP,cursor="crosshair",relief="flat",bd=0)
        self.mini_preview.bind("<Enter>",self._zoom_start)
        self.mini_preview.bind("<Leave>",self._zoom_end)
        self.overlay_hint=self._label(shell,"Ctrl+Alt+P   Pause / Resume       Ctrl+Alt+S   Stop",8,CYAN)
        self.overlay_hint.pack(anchor="w")
        self.zoom=None
        self._hover_id=None
        self._zoom_target=None

    def _protect_overlay(self,widget):
        # Do not activate the panel when clicking over SAP. Exclude it from
        # screen captures where the Windows compositor supports this option.
        if sys.platform!="win32":
            return
        try:
            u=ctypes.windll.user32
            u.GetAncestor.restype=wintypes.HWND
            hwnd=wintypes.HWND(u.GetAncestor(wintypes.HWND(widget.winfo_id()),2))
            style=u.GetWindowLongW(hwnd,-20)
            u.SetWindowLongW(hwnd,-20,style|0x08000000|0x80)
            if not u.SetWindowDisplayAffinity(hwnd,0x11):
                core.logger.debug("Windows capture exclusion unavailable.")
        except Exception:
            core.logger.debug("Overlay window flags unavailable",exc_info=True)

    def _show_mini_bar(self,visible):
        bar=self.mini_bar
        if not visible:
            self._zoom_end()
            bar.withdraw()
            return
        if not bar.winfo_viewable():
            bar.update_idletasks()
            x=max(0,self.winfo_screenwidth()-bar.winfo_reqwidth()-12)
            bar.geometry(f"+{x}+3")
            self._protect_overlay(bar)
            bar.deiconify()
            self._protect_overlay(bar)

    def _zoom_start(self,event):
        self._zoom_end()
        self._zoom_target=event.widget
        self._hover_id=self.after(330,self._zoom_show)

    def _zoom_show(self):
        self._hover_id=None
        if self.latest_screen is None or self._zoom_target is None:
            return
        if self.worker and self.worker.is_alive() and self.state!="paused":
            return
        popup=self.zoom=tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.attributes("-topmost",True)
        sw,sh=self.winfo_screenwidth(),self.winfo_screenheight()
        w,h=int(sw*.79),int(sh*.76)
        popup.geometry(f"{w}x{h}+{(sw-w)//2}+{(sh-h)//2}")
        popup.configure(bg=CYAN)
        photo=self.latest_screen.copy()
        photo.thumbnail((w-8,h-8),Image.Resampling.LANCZOS)
        self.zoom_photo=ImageTk.PhotoImage(photo)
        tk.Label(popup,image=self.zoom_photo,bg=DEEP).pack(fill="both",expand=True,padx=2,pady=2)
        self._protect_overlay(popup)
        popup.deiconify()
        self._zoom_watch()

    def _zoom_watch(self):
        t=self._zoom_target
        if not self.zoom or not t:
            return
        x,y=self.winfo_pointerxy()
        if not (0<=x-t.winfo_rootx()<t.winfo_width() and 0<=y-t.winfo_rooty()<t.winfo_height()):
            self._zoom_end()
        else:
            self._hover_id=self.after(90,self._zoom_watch)

    def _zoom_end(self,event=None):
        if event is not None and self.zoom:
            return
        if self._hover_id is not None:
            self.after_cancel(self._hover_id)
            self._hover_id=None
        if self.zoom:
            self.zoom.destroy()
        self.zoom=None
        self._zoom_target=None
        self.zoom_photo=None


    def _start_hotkeys(self):
        """Global hotkeys so Pause/Stop work while SAP has the keyboard focus."""
        def loop():
            user32 = ctypes.windll.user32
            ok_pause = user32.RegisterHotKey(None, HOTKEY_PAUSE, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("P"))
            ok_stop = user32.RegisterHotKey(None, HOTKEY_STOP, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("S"))
            if not (ok_pause and ok_stop):
                core.logger.warning("Global hotkeys Ctrl+Alt+P / Ctrl+Alt+S could not be registered (already in use).")
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY:
                    self.queue.put(("event", "hotkey", {"id": msg.wParam}))
        threading.Thread(target=loop, daemon=True).start()

    # --------------------------------------------------------------- settings
    def _settings_from_ui(self):
        last_row = self.var_last_row.get() or None
        return core.Settings(
            csv_file=Path(self.var_csv.get()),
            industry=self.var_industry.get().strip(),
            material_type=self.var_material_type.get().strip(),
            first_row=self.var_first_row.get(),
            last_row=last_row,
            stop_after_success=self.var_stop_after_success.get(),
            continue_on_error=self.var_continue.get(),
            skip_done=self.var_skip_done.get(),
            screen_timeout=float(self.var_timeout.get()),
            save_screens=self.var_save_screens.get(),
            sap_window=self.var_sap_session.get().strip() or None,
            plant=self.var_plant.get().strip(),
            mrp_status=self.var_mrp_status.get().strip(),
            run_mm01=self.var_run_mm01.get(),
            run_mmsc=self.var_run_mmsc.get(),
            run_cs01=self.var_run_cs01.get(),
            run_mm02=self.var_run_mm02.get(),
            run_ca01=self.var_run_ca01.get(),
            ca01_status=self.var_ca01_status.get().strip().upper(),
            ca01_reference=self.var_ca01_reference.get().strip().upper(),
            locations=self._locations_from_ui(),
            mmsc_rows_per_page=int(self.var_rows_per_page.get() or 10),
            classification_next=self.var_class_next.get().strip(),
        )

    def _locations_from_ui(self):
        if not hasattr(self, "locations_text"):
            return list(core.DEFAULT_LOCATIONS)
        return [line.strip() for line in self.locations_text.get("1.0", "end").splitlines() if line.strip()]

    def _save_form(self):
        try:
            self._settings_from_ui()
            self._save_settings()
        except (ValueError,tk.TclError,OSError) as exc:
            messagebox.showerror("Settings",str(exc))
            return
        self.var_summary.set("Settings saved")

    def _save_settings(self):
        data = {
            "csv": self.var_csv.get(),
            "industry": self.var_industry.get(),
            "material_type": self.var_material_type.get(),
            "plant": self.var_plant.get(),
            "mrp_status": self.var_mrp_status.get(),
            "run_mm01": self.var_run_mm01.get(),
            "run_mmsc": self.var_run_mmsc.get(),
            "run_cs01": self.var_run_cs01.get(),
            "run_mm02_e001": self.var_run_mm02.get(),
            "run_ca01": self.var_run_ca01.get(),
            "ca01_status": self.var_ca01_status.get(),
            "ca01_reference": self.var_ca01_reference.get().strip().upper(),
            "locations": self._locations_from_ui(),
            "rows_per_page": self.var_rows_per_page.get(),
            "classification_next": self.var_class_next.get(),
            "first_row": self.var_first_row.get(),
            "last_row": self.var_last_row.get(),
            "timeout": self.var_timeout.get(),
            "stop_after_success": self.var_stop_after_success.get(),
            "continue_on_error": self.var_continue.get(),
            "skip_done": self.var_skip_done.get(),
            "save_screens": self.var_save_screens.get(),
            "level": self.var_level.get(),
        }
        try:
            SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError as exc:
            core.logger.warning("Unable to save settings: %s",exc)
            raise

    def _load_settings(self):
        if not SETTINGS_FILE.is_file():
            return
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.var_csv.set(data.get("csv", self.var_csv.get()))
        self.var_industry.set(data.get("industry", self.var_industry.get()))
        self.var_material_type.set(data.get("material_type", self.var_material_type.get()))
        self.var_plant.set(data.get("plant", self.var_plant.get()))
        self.var_mrp_status.set(data.get("mrp_status", self.var_mrp_status.get()))
        self.var_run_mm01.set(data.get("run_mm01", True))
        self.var_run_mmsc.set(data.get("run_mmsc", True))
        self.var_run_cs01.set(data.get("run_cs01", True))
        self.var_run_mm02.set(data.get("run_mm02_e001",False))
        self.var_run_ca01.set(data.get("run_ca01",False))
        self.var_ca01_status.set(str(data.get("ca01_status","4")))
        self.var_ca01_reference.set(data.get("ca01_reference",core.CA01_REFERENCE))
        self.var_rows_per_page.set(data.get("rows_per_page", 10))
        self._pending_locations = data.get("locations")
        self.var_class_next.set(data.get("classification_next", ""))
        self.var_first_row.set(data.get("first_row", self.var_first_row.get()))
        self.var_last_row.set(data.get("last_row", self.var_last_row.get()))
        self.var_timeout.set(data.get("timeout", self.var_timeout.get()))
        self.var_stop_after_success.set(data.get("stop_after_success", False))
        self.var_continue.set(data.get("continue_on_error",False))
        self.var_skip_done.set(data.get("skip_done", False))
        self.var_save_screens.set(data.get("save_screens", False))
        self.var_level.set(data.get("level", "INFO"))

    # ---------------------------------------------------------------- actions
    def _browse_csv(self):
        path = filedialog.askopenfilename(
            title="Select material CSV",
            initialdir=str(Path(self.var_csv.get()).parent),
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if path:
            self.var_csv.set(path)
            self._load_csv_table()

    def _load_csv_table(self):
        self.table.delete(*self.table.get_children())
        csv_file = Path(self.var_csv.get())
        if not csv_file.is_file():
            core.logger.warning(f"CSV file not found: {csv_file}")
            return
        try:
            with csv_file.open("r",encoding="utf-8-sig",newline="") as stream:
                rows=list(csv.reader(stream))
        except Exception as error:
            core.logger.error(f"Could not read CSV: {error}")
            return
        count = 0
        for index in range(core.FIRST_DATA_ROW - 1, len(rows)):
            row = rows[index]
            material = core.cell(row, core.MATERIAL_COLUMN)
            if not material:
                continue
            status = core.cell(row, core.STATUS_COLUMN)
            self.table.insert(
                "", "end", iid=str(index + 1),
                values=(
                    index + 1, material, core.cell(row, core.DESCRIPTION_COLUMN),
                    core.cell(row, core.GROSS_WEIGHT_COLUMN), core.cell(row, core.NET_WEIGHT_COLUMN),
                    core.cell(row, core.WEIGHT_UNIT_COLUMN), core.cell(row, core.REFERENCE_COLUMN),
                    core.cell(row, core.LEVEL3_COLUMN), core.cell(row, core.LEVEL4_COLUMN), status, core.cell(row,12),core.cell(row,13),core.cell(row,14),core.cell(row,15),core.cell(row,16),
                ),
                tags=(status_tag(status),),
            )
            count += 1
        core.logger.info(f"Loaded {count} material row(s) from {csv_file.name}.")

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        try:
            settings = self._settings_from_ui()
            core.validate_sap_settings(settings)
            if settings.first_row<core.FIRST_DATA_ROW or (settings.last_row and settings.last_row<settings.first_row):
                raise ValueError(f"Start at row {core.FIRST_DATA_ROW} or later. End must be 0 or at least the start row.")
            if settings.screen_timeout<1 or not 1<=self.var_rows_per_page.get()<=50:
                raise ValueError("Enter a positive timeout and 1 to 50 locations per page.")
        except (tk.TclError,ValueError) as error:
            messagebox.showerror("Check settings",str(error))
            return
        if not settings.csv_file.is_file():
            messagebox.showerror("CSV missing", f"CSV file not found:\n{settings.csv_file}")
            return
        if not (settings.run_mm01 or settings.run_mmsc or settings.run_cs01 or settings.run_ca01 or settings.run_mm02):
            messagebox.showerror("No step selected", "Enable MM01, MMSC, CS01, CA01 or MM02 under Steps.")
            return
        if settings.run_ca01 and not settings.ca01_reference:
            messagebox.showerror("CA01 reference","Enter a routing reference material.")
            return
        if settings.run_mmsc and not settings.locations:
            messagebox.showerror("No storage locations", "Enter at least one storage location for MMSC.")
            return
        if settings.run_mm01 and (not settings.industry or not settings.material_type):
            messagebox.showerror("Missing values", "Industry and Material Type must not be empty.")
            return
        if core.sap_window_status() is None:
            if not messagebox.askyesno(
                "SAP window not found",
                "No L1P/200 SAP GUI window is open.\nStart anyway (the run will fail immediately)?",
            ):
                return
        if len(core.list_sap_windows()) > 1 and not settings.sap_window:
            messagebox.showerror("Select SAP session", "Several L1P/200 sessions are open; choose one under 'SAP session'.")
            return
        try:
            self._save_settings()
            log_file=core.setup_logging(console=False)
        except OSError as exc:
            messagebox.showerror("Cannot write to the tool folder",str(exc))
            return
        self.var_log_file.set(f"Log file: {log_file}")
        core.CONTROL.reset()
        self._zoom_end()
        self.run_started = core.CONTROL.now()
        self.var_summary.set("Starting")
        self.failures.clear()
        self.errors.delete(*self.errors.get_children())
        self.tabs.tab(self.errors_page,text="Errors (0)")
        self.var_current.set("Preparing SAP")
        self.overlay_step.set("VW_FillFast   ·   Preparing SAP")
        self.var_ok.set("0")
        self.var_bad.set("0")
        self.var_left.set("0")
        self.latest_screen=None
        self.preview.configure(image="",text="Waiting for SAP")
        self._load_csv_table()
        self.progress["value"] = 0
        self.var_progress_text.set("0 / 0")
        self.var_step.set("starting")
        self.withdraw()
        self._set_state("running")
        core.logger.info("=== Run started from control panel ===")
        core.logger.info(
            f"Settings: csv={settings.csv_file.name} rows={settings.first_row}-{settings.last_row or 'end'} "
            f"industry={settings.industry!r} type={settings.material_type!r} plant={settings.plant!r} mrp_status={settings.mrp_status!r} "
            f"stop_after_success={settings.stop_after_success} skip_done={settings.skip_done} "
            f"steps: mm01={settings.run_mm01} mmsc={settings.run_mmsc} cs01={settings.run_cs01} ca01={settings.run_ca01} mm02={settings.run_mm02} overall_status={settings.ca01_status} routing_ref={settings.ca01_reference} locations={len(settings.locations)} "
            f"timeout={settings.screen_timeout}s save_screens={settings.save_screens}"
        )
        self.worker = threading.Thread(target=self._worker_main, args=(settings,), daemon=True)
        self.worker.start()

    def _worker_main(self, settings):
        problem=None
        result="Stopped · See activity log"
        try:
            summary=core.run(settings,prepared=True)
            result="Stopped" if summary["stopped"] else "Finished"
            result+=f" · {summary['processed']} complete · {summary['failed']} failed"
        except pyautogui_failsafe_exception() as error:
            problem="Mouse fail-safe triggered. Move the pointer away from the screen corner and check SAP before restarting."
            core.logger.error(f"PyAutoGUI fail-safe triggered (mouse in a screen corner): {error}")
        except Exception as error:
            core.logger.error(f"Stopped safely: {error}")
            core.logger.debug("Traceback:", exc_info=True)
            path=getattr(error,"screenshot_path",None) or core.save_error_screenshot()
            problem=self._error_text(error,path)
            core.logger.error("SAP was not closed, restarted, or logged off.")
        finally:
            core.logger.info("=== Run finished ===")
            self.queue.put(("event", "finished", {"result":result,"problem":problem}))

    @staticmethod
    def _error_text(error,path):
        context=getattr(error,"row_context",None)
        lines=[]
        if context:
            row,material,transaction=context
            lines.append(f"CSV row {row}   ·   Material {material}   ·   {transaction}")
        lines.append(str(error).strip() or type(error).__name__)
        if "save" in str(error).casefold():
            lines.append("Verify the save in SAP before retrying this material.")
        if path:
            lines.append(f"Screenshot saved in\n{path}")
        lines.append("See the Activity log for the complete error.")
        return "\n\n".join(lines)

    def _toggle_pause(self):
        if self.state not in ("running","pausing","paused"):
            return
        self._zoom_end()
        if core.CONTROL.paused:
            self.mini_preview.pack_forget()
            self.mini_bar.update_idletasks()
            core.CONTROL.resume()
            self.btn_pause.configure(text="\u23F8  Pause")
            self._set_state("running")
        else:
            core.CONTROL.pause()
            self.btn_pause.configure(text="\u25B6  Resume")
            self._set_state("pausing")
            core.logger.warning("Pause requested; the worker pauses at the next safe point.")

    def _stop(self):
        self._zoom_end()
        core.CONTROL.request_stop()
        core.logger.warning("Stop requested; the worker stops at the next safe point.")
        self._set_state("stopping")
        self.btn_stop.configure(state="disabled")
        self.btn_pause.configure(state="disabled")

    def _screenshot_now(self):
        try:
            path = core.save_error_screenshot()
            if path:
                core.logger.info(f"Manual screenshot saved: {path}")
        except Exception as error:
            core.logger.error(f"Screenshot failed: {error}")

    def _export_log(self):
        path = filedialog.asksaveasfilename(
            title="Export shown log", defaultextension=".log",
            initialdir=str(core.LOG_DIR), initialfile=f"sap_mm01_export_{time.strftime('%Y%m%d_%H%M%S')}.log",
            filetypes=[("Log files", "*.log"), ("Text files", "*.txt")],
        )
        if not path:
            return
        text = self.log.get("1.0", "end-1c")
        Path(path).write_text(text, encoding="utf-8")
        core.logger.info(f"Log view exported to {path}")

    def _clear_log(self):
        self.records.clear()
        self._render_log()

    def _open_path(self, path):
        path = Path(path)
        if not path.exists() and path.suffix == "":
            path.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            messagebox.showinfo("Not found", f"{path} does not exist.")
            return
        if sys.platform.startswith("win"):
            os.startfile(str(path))
        else:
            subprocess.Popen(["xdg-open", str(path)])

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("Automation running", "The automation is still running. Stop it and close?"):
                return
            self._closing=True
            self._stop()
            return
        try:
            self._save_settings()
        except (ValueError,tk.TclError,OSError):
            pass
        core.EVENTS.unsubscribe(self._on_event)
        self.destroy()

    # ------------------------------------------------------------- event flow
    def _on_event(self, kind, data):
        # Called from the worker thread; hand over to the Tk thread.
        if kind == "screen":
            self.latest_screen = data["image"]
            self.latest_screen_at = time.time()
            return
        self.queue.put(("event", kind, data))

    def _drain_queue(self):
        new_records = []
        try:
            while True:
                item = self.queue.get_nowait()
                if isinstance(item, logging.LogRecord):
                    new_records.append(item)
                else:
                    _, kind, data = item
                    self._handle_event(kind, data)
        except queue.Empty:
            pass
        if new_records:
            self.records.extend(new_records)
            if len(self.records) > MAX_LOG_RECORDS:
                del self.records[: len(self.records) - MAX_LOG_RECORDS]
                self._render_log()
            else:
                for record in new_records:
                    self._append_record(record)
            self.var_log_count.set(f"{len(self.records)} records")
        if not self.worker or not self.worker.is_alive():
            self._update_preview()
        self.after(100, self._drain_queue)

    def _handle_event(self, kind, data):
        if kind=="failure":
            key=str(data["row"])
            self.failures[key]=data
            self.errors.insert("","end",iid=key,values=(key,data["material"],data["transaction"],data["message"]))
            self.tabs.tab(self.errors_page,text=f"Errors ({len(self.failures)})")
        elif kind=="current":
            text=f"Row {data['row']}   ·   {data['material']}   ·   {data['transaction']}   ·   {data['index']}/{data['total']}"
            self.var_current.set(text)
            self.overlay_step.set(text)
        elif kind == "row":
            row = str(data["row"])
            status = data["status"]
            if self.table.exists(row):
                values = list(self.table.item(row, "values"))
                values[-6] = status
                if "marks" in data:
                    values[-5:] = data["marks"]
                self.table.item(row, values=values, tags=(status_tag(status),))
                self.table.see(row)
        elif kind == "step":
            self.var_step.set(data["text"])
        elif kind == "progress":
            self.var_ok.set(str(data.get("success",0)))
            self.var_bad.set(str(data.get("failed",0)))
            self.var_left.set(str(max(0,data["total"]-data["done"])))
            self.var_summary.set(f"{self.var_ok.get()} complete   ·   {self.var_bad.get()} failed")
            total = max(1, data["total"])
            self.progress["maximum"] = total
            self.progress["value"] = data["done"]
            self.var_progress_text.set(f"{data['done']} / {data['total']}")
        elif kind == "state":
            if data["state"]!="idle" and not core.CONTROL.stop_requested:
                if data["state"]=="paused" and core.CONTROL.paused:
                    self._set_state("paused")
                elif data["state"]=="running" and not core.CONTROL.paused:
                    self._set_state("running")
        elif kind == "env":
            sessions = data["sessions"]
            if sessions:
                self.var_sap.set(f"SAP sessions: {len(sessions)}")
            else:
                self.var_sap.set("SAP window: NOT FOUND")
            # Keep the selector in sync with what is open; titles change with the screen.
            current = self.var_sap_session.get()
            self.session_box["values"] = sessions
            if sessions and (not current or current not in sessions):
                same_session = next((s for s in sessions if core.SAP_TITLE.search(current or "") and
                                     core.SAP_TITLE.search(current).group(0).casefold() in s.casefold()), None)
                if same_session:
                    self.var_sap_session.set(same_session)
                elif len(sessions) == 1 or not current:
                    self.var_sap_session.set(sessions[0])
            elif not sessions:
                self.var_sap_session.set("")
            tess = data["tesseract"]
            self.var_tesseract.set(f"Tesseract: {tess}" if tess else "Tesseract: NOT FOUND")
        elif kind == "hotkey":
            if self.state in ("running", "paused", "pausing"):
                if data["id"] == HOTKEY_PAUSE:
                    core.logger.info("Hotkey Ctrl+Alt+P received.")
                    self._toggle_pause()
                elif data["id"] == HOTKEY_STOP:
                    core.logger.info("Hotkey Ctrl+Alt+S received.")
                    self._stop()
        elif kind == "finished":
            self._set_state("idle")
            self.var_step.set(data["result"])
            self.var_summary.set(data["result"])
            if self.failures:
                self.tabs.select(self.errors_page)
            elif data["result"].startswith("Stopped · See"):
                self.tabs.select(2)
            if self._closing:
                self.after(100,self._on_close)
                return
            self._load_csv_table()
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(300, lambda: self.attributes("-topmost", False))
            if data.get("problem"):
                messagebox.showerror("VW_FillFast · Batch stopped",data["problem"],parent=self)

    def _set_state(self,state):
        self.state=state
        active=state!="idle"
        can_control=active and state!="stopping"
        self.var_state.set(state.capitalize())
        self.lbl_state.configure(fg={"idle":MUTED,"paused":"#ffcf70","stopping":"#ff92a7"}.get(state,CYAN))
        self.btn_start.configure(state="disabled" if active else "normal")
        for b in (self.btn_pause,self.mini_pause):
            b.configure(state="normal" if can_control else "disabled",text="Resume" if state in ("paused","pausing") else "Pause")
        for b in (self.btn_stop,self.mini_stop):
            b.configure(state="normal" if can_control else "disabled")
        if state=="paused" and self.latest_screen is not None:
            thumb=self.latest_screen.copy()
            thumb.thumbnail((300,138),Image.Resampling.BILINEAR)
            self.mini_photo=ImageTk.PhotoImage(thumb)
            self.mini_preview.configure(image=self.mini_photo)
            self.mini_preview.pack(pady=(4,2))
        else:
            self.mini_preview.pack_forget()
        self.overlay_hint.configure(text="Hover over the screen to enlarge it" if state=="paused" else "Ctrl+Alt+P   Pause / Resume       Ctrl+Alt+S   Stop")
        self._show_mini_bar(active)
        self._update_mini_text()
        if not active:
            self.run_started=None

    def _update_mini_text(self):
        if self.run_started is not None:
            elapsed=max(0,int(core.CONTROL.now()-self.run_started))
            stamp=f"{elapsed//3600:02}:{elapsed//60%60:02}:{elapsed%60:02}"
            self.var_elapsed.set(stamp)
            self.var_mini.set(f"{self.state.capitalize()}   {stamp}")


    def _record_visible(self, record):
        level = self.var_level.get()
        if level != "ALL" and record.levelno < logging.getLevelName(level):
            return False
        needle = self.var_search.get().strip().casefold()
        return not needle or needle in record.getMessage().casefold()

    def _format(self, record):
        return f"{time.strftime('%H:%M:%S', time.localtime(record.created))} {record.levelname:<7} {record.getMessage()}"

    def _append_record(self, record):
        if not self._record_visible(record):
            return
        self.log.configure(state="normal")
        start = self.log.index("end-1c")
        self.log.insert("end", self._format(record) + "\n", (record.levelname,))
        needle = self.var_search.get().strip()
        if needle:
            self._highlight(start, needle)
        self.log.configure(state="disabled")
        if self.var_autoscroll.get():
            self.log.see("end")

    def _highlight(self, start, needle):
        index = start
        while True:
            index = self.log.search(needle, index, stopindex="end", nocase=True)
            if not index:
                break
            end = f"{index}+{len(needle)}c"
            self.log.tag_add("match", index, end)
            index = end

    def _render_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        for record in self.records:
            self._append_record(record)
        self.var_log_count.set(f"{len(self.records)} records")

    # -------------------------------------------------------------- monitors
    def _update_preview(self):
        image = self.latest_screen
        if image is None or self.latest_screen_at <= getattr(self, "_shown_at", 0):
            return
        self._shown_at = self.latest_screen_at
        width = max(200, self.preview.winfo_width() - 8)
        height = max(120, self.preview.winfo_height() - 8)
        thumb = image.copy()
        thumb.thumbnail((width, height), Image.Resampling.BILINEAR)
        self.preview_photo = ImageTk.PhotoImage(thumb)
        self.preview.configure(image=self.preview_photo,text="")
        self.var_preview_time.set(f"Captured {time.strftime('%H:%M:%S', time.localtime(self.latest_screen_at))}")

    def _poll_environment(self):
        def worker():
            sessions = core.list_sap_windows()
            tess = core.tesseract_status()
            self.queue.put(("event", "env", {"sessions": sessions, "tesseract": tess}))
        threading.Thread(target=worker, daemon=True).start()
        self.after(3000, self._poll_environment)

    def _tick(self):
        if self.run_started is not None:
            self._update_mini_text()
        self.after(250,self._tick)



def pyautogui_failsafe_exception():
    import pyautogui
    return pyautogui.FailSafeException


if __name__ == "__main__":
    app = ControlPanel()
    app.mainloop()
