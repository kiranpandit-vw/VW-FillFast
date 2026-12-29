"""VW_FillFast | Windows SAP material automation. Run python vw_fillfast.py."""
import csv
import io
import tempfile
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
import defult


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


def status_tag(status,condition=""):
    text = status.casefold()
    if text.startswith("running"):
        return "running"
    if condition.casefold()=="suspected":
        return "error"
    if condition.casefold()=="done":
        return "success"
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
        self.title("VW_FillFast · v48")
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
        self._dirty=False
        self._table_path=None
        self._hint=tk.StringVar(value="Click a material to copy • Double-click any cell to edit")
        self.var_all_codes = tk.BooleanVar(value=False)
        self.var_ca01_reference = tk.StringVar(value=core.CA01_REFERENCE)
        self.var_rows_per_page = tk.IntVar(value=10)
        self.var_class_next = tk.StringVar(value="")
        self.var_first_row = tk.IntVar(value=core.FIRST_DATA_ROW)
        self.var_last_row = tk.IntVar(value=0)
        self._chosen=None
        self._scope=tk.StringVar(value="CSV rows")
        self._column_filters={}
        self._filter_file=None
        self._filter_text=tk.StringVar()
        self._filter_condition=tk.StringVar(value="All")
        self._visible_count=tk.StringVar()
        self._rows=[]
        for var in (self.var_first_row,self.var_last_row,self.var_csv):
            var.trace_add("write",self._clear_selection)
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
        self.var_average=tk.StringVar(value="Average per material  —")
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
        style.configure("Setup.TCheckbutton",foreground=CYAN)
        style.configure("Optional.TCheckbutton",foreground=MUTED)
        style.configure("TNotebook",background=BG,borderwidth=0,tabmargins=0)
        style.configure("TNotebook.Tab",padding=(17,8),background=BG,foreground=MUTED,borderwidth=0)
        style.map("TNotebook.Tab",background=[("selected",EDGE),("active",PANEL)],
                  foreground=[("selected",CYAN),("active",WHITE)])
        style.configure("Treeview",foreground=WHITE,font=("Segoe UI",10),background=DEEP,fieldbackground=DEEP,rowheight=30,borderwidth=0)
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
        note=self._label(controls,"Supported Language SAP - English",9,CYAN)
        note.configure(wraplength=210,anchor="e",justify="right")
        note.pack(side="right",padx=(6,10))
        summary=self._label(controls,self.var_summary,10,MUTED)
        summary.configure(anchor="w",width=1)
        summary.pack(side="left",fill="x",expand=True,padx=6)
        self.tabs=ttk.Notebook(self)
        self.tabs.pack(fill="both",expand=True,padx=16,pady=(8,10))
        dashboard=tk.Frame(self.tabs,bg=BG)
        table_frame=tk.Frame(self.tabs,bg=PANEL,padx=12,pady=12)
        log_frame=ttk.Frame(self.tabs,padding=12)
        config=tk.Frame(self.tabs,bg=PANEL,padx=18,pady=12)
        for widget,title in ((dashboard,"Overview"),(table_frame,"Materials"),(log_frame,"Activity log"),(config,"SAP settings")):
            self.tabs.add(widget,text=title)
        dashboard.columnconfigure(1,weight=1)
        dashboard.rowconfigure(2,weight=1)
        connection=tk.Frame(dashboard,bg=PANEL,padx=14,pady=7)
        connection.grid(row=0,column=0,columnspan=2,sticky="ew",pady=(8,0))
        self._label(connection,"SAP connection",10,WHITE,True).pack(side="left",padx=(0,14))
        self.sap_badge=self._label(connection,self.var_sap,10,CYAN,True)
        self.sap_badge.pack(side="right",padx=(14,2))
        self.session_box=ttk.Combobox(connection,textvariable=self.var_sap_session,state="readonly",width=22)
        self.session_box.pack(side="left",expand=True,fill="x")
        source=tk.Frame(dashboard,bg=PANEL,padx=14,pady=9)
        source.grid(row=1,column=0,columnspan=2,sticky="ew",pady=(8,10))
        self._label(source,"Source CSV",10,WHITE,True).pack(side="left",padx=(0,12))
        for title,action in (("Open",lambda:self._open_path(self.var_csv.get())),("Reload",self._load_csv_table),("Browse",self._browse_csv)):
            self._button(source,title,action).pack(side="right",padx=(6,0))
        ttk.Entry(source,textvariable=self.var_csv,width=18).pack(side="left",fill="x",expand=True)
        side=tk.Frame(dashboard,bg=PANEL)
        side.grid(row=2,column=0,sticky="nsew",padx=(0,10))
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
        self._label(rail,"Defaults save during the first MM01\nand MM02 in each batch.",9,MUTED).pack(anchor="w",pady=4)
        tk.Frame(rail,bg=EDGE,height=1).pack(fill="x",pady=3)
        self.all_codes_button=ttk.Checkbutton(rail,text="Select all T-codes",
            variable=self.var_all_codes,command=self._toggle_all_codes)
        self.all_codes_button.pack(anchor="w",pady=(1,3))
        codes=(("mm01","Create material"),("mmsc","Storage locations"),("cs01","Material BOM"),
               ("ca01","Create routing"),("mm02","MRP 4 · Save E001"))
        self.code_vars=[getattr(self,"var_run_"+key) for key,_ in codes]
        self.code_buttons=[]
        for i,(key,label) in enumerate(codes,1):
            line=tk.Frame(rail,bg=PANEL)
            line.pack(fill="x",pady=1)
            var=self.code_vars[i-1]
            button=ttk.Checkbutton(line,text=f"{key.upper()}    {label}",variable=var)
            button.pack(side="left")
            self.code_buttons.append(button)
            var.trace_add("write",self._sync_all_codes)
            self._label(line,"LMNOPQ"[i],9,MUTED,True).pack(side="right",padx=(18,2))
        tk.Frame(rail,bg=EDGE,height=1).pack(fill="x",pady=8)
        self._sync_all_codes()
        self._label(rail,self._scope,11,WHITE,True).pack(anchor="w")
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
        railview.configure(yscrollincrement=16)
        main=tk.Frame(dashboard,bg=BG)
        main.grid(row=2,column=1,sticky="nsew")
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
        current_line=tk.Frame(cur,bg=PANEL)
        current_line.pack(fill="x")
        self._label(current_line,self.var_average,10,WHITE,True).pack(side="right",padx=(8,0))
        self._label(current_line,self.var_current,10,CYAN,True).pack(side="left",anchor="w")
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
        settings_view=tk.Canvas(config,bg=PANEL,highlightthickness=0,bd=0,yscrollincrement=16)
        settings_bar=ttk.Scrollbar(config,orient="vertical",command=settings_view.yview)
        settings_view.configure(yscrollcommand=settings_bar.set)
        settings_bar.pack(side="right",fill="y")
        settings_view.pack(side="left",fill="both",expand=True)
        form=tk.Frame(settings_view,bg=PANEL)
        form_id=settings_view.create_window(0,0,window=form,anchor="nw")
        self._settings_page(form)
        def size_form(event):
            width=settings_view.winfo_width()
            height=max(form.winfo_reqheight(),settings_view.winfo_height())
            settings_view.itemconfigure(form_id,width=width,height=height)
            settings_view.configure(scrollregion=(0,0,width,height))
        settings_view.bind("<Configure>",size_form)
        form.bind("<Configure>",size_form)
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
        sx=ttk.Scrollbar(errors,orient="horizontal",command=self.errors.xview)
        self.errors.configure(xscrollcommand=sx.set)
        sx.pack(side="bottom",fill="x")
        self.errors.pack(fill="both",expand=True)
        bar=tk.Frame(table_frame,bg=PANEL)
        bar.pack(fill="x",pady=(0,10))
        self._label(bar,"Materials",12,WHITE,True).pack(side="left")
        self.save_csv_button=self._button(bar,"Save CSV",self._save_table,CYAN,BG)
        self.save_csv_button.pack(side="right")
        self._button(bar,"Reload",self._load_csv_table).pack(side="right",padx=6)
        self._button(bar,"Use selected rows",self._use_rows).pack(side="right")
        filters=tk.Frame(table_frame,bg=PANEL)
        filters.pack(fill="x",pady=(0,8))
        self._label(filters,"Search",9,MUTED).pack(side="left")
        ttk.Entry(filters,textvariable=self._filter_text,width=22).pack(side="left",padx=8,fill="x",expand=True)
        ttk.Combobox(filters,textvariable=self._filter_condition,state="readonly",width=13,
                     values=("All","Suspected","Done","Pending")).pack(side="left")
        self._button(filters,"Clear all",self._reset_filters).pack(side="left",padx=6)
        self._label(filters,self._visible_count,9,WHITE,True).pack(side="right")
        self._button(bar,"Select visible",self._select_visible).pack(side="right",padx=6)
        self._label(table_frame,self._hint,9,CYAN).pack(anchor="w",pady=(0,8))
        self._value=tk.StringVar()
        ttk.Entry(table_frame,textvariable=self._value,state="readonly").pack(fill="x",pady=(0,8))
        self._titles=("Material","Description","Gross weight","Net weight","Unit","Column F","Column G",
                      "Reference","Level 4","Level 3","MRP controller","Status and notes",
                      "MM01","MMSC","CS01","CA01","MM02","Actual Condition",core.TIME_HEADER)
        widths=(190,285,145,145,95,155,155,210,140,140,165,420,235,235,235,235,235,185,160)
        grid=tk.Frame(table_frame,bg=DEEP,width=400,height=180)
        grid.pack(fill="both",expand=True)
        grid.grid_propagate(False)
        grid.grid_columnconfigure(0,weight=1)
        grid.grid_rowconfigure(0,weight=1)
        self.table=ttk.Treeview(grid,columns=("row",*tuple("ABCDEFGHIJKLMNOPQRS")),show="headings",height=10)
        self._headers=list(self._titles)
        self.table.heading("row",text="Row")
        self.table.column("row",width=62,stretch=False)
        for i,key in enumerate("ABCDEFGHIJKLMNOPQRS"):
            self.table.heading(key,anchor="w",command=lambda index=i:self._column_menu(index))
            self.table.column(key,width=widths[i],minwidth=80,anchor="w",stretch=False)
        self._update_headings()
        self.table.bind("<ButtonRelease-1>",self._copy_material)
        self.table.bind("<Button-3>",self._heading_menu)
        self.table.bind("<Double-1>",self._edit_cell)
        for tag, color in STATUS_TAGS.items():
            self.table.tag_configure(tag, background=color)
        # Reserve both tracks before laying out the wide, fixed-width table.
        for axis in ("Vertical","Horizontal"):
            key="Materials."+axis+".TScrollbar"
            style.configure(key,width=18,arrowsize=18,background="#6383a9",
                            troughcolor=DEEP,arrowcolor=WHITE,borderwidth=0)
            style.map(key,background=[("active",CYAN),("pressed",ACCENT)])
        sy=ttk.Scrollbar(grid,orient="vertical",command=self.table.yview,style="Materials.Vertical.TScrollbar")
        sx=ttk.Scrollbar(grid,orient="horizontal",command=self.table.xview,style="Materials.Horizontal.TScrollbar")
        self.table.configure(yscrollcommand=sy.set,xscrollcommand=sx.set)
        self.table.grid(row=0,column=0,sticky="nsew")
        sy.grid(row=0,column=1,sticky="ns")
        sx.grid(row=1,column=0,sticky="ew")
        self.table.bind("<Control-a>",self._select_visible)
        self.bind("<Control-s>",lambda e:self._save_table() if self.tabs.index("current")==1 else None)
        for var in (self._filter_text,self._filter_condition):
            var.trace_add("write",self._filter_changed)
        self.table.configure(displaycolumns=("row",*tuple("ASRLMNOPQBCDEHIJKFG")))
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
        self._scroll_pages=(railview,self.table,self.log,settings_view,self.errors)
        self._install_wheel(self)



    def _settings_page(self,parent):
        parent.columnconfigure(1,weight=1)
        parent.columnconfigure(3,weight=1)
        self._label(parent,"Material settings",12,CYAN,True).grid(row=0,column=0,columnspan=2,sticky="w",pady=6)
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

    def _clear_selection(self,*_):
        self._chosen=None
        self._scope.set("CSV rows")

    def _use_rows(self):
        numbers=sorted(map(int,self.table.selection()))
        if not numbers:
            self._hint.set("Select one or more rows first.")
            return
        if self._table_path!=Path(self.var_csv.get()).resolve():
            messagebox.showwarning("CSV changed","Reload the selected file first.",parent=self)
            return
        self.var_first_row.set(numbers[0])
        self.var_last_row.set(numbers[-1])
        self._chosen={n:core.cell(self._rows[n-1],0) for n in numbers}
        self._scope.set(f"CSV rows · {len(numbers)} selected")
        self.var_skip_done.set(False)
        self.tabs.select(0)

    def _install_wheel(self,root,local=None):
        # Bind before widget classes so one gesture cannot scroll twice or
        # change a T-code option, spinbox, or SAP session unintentionally.
        def route(event):
            if local is not None:
                return self._wheel(event,local)
            try:
                under=self.winfo_containing(event.x_root,event.y_root)
                if under is None or under.winfo_toplevel()!=self:
                    return
                view=self._scroll_pages[self.tabs.index("current")]
                if under is self.locations_text:
                    first,last=self.locations_text.yview()
                    up=event.num==4 or event.delta>0
                    if (up and first>0) or (not up and last<1):
                        view=self.locations_text
                return self._wheel(event,view)
            except (tk.TclError,KeyError):
                return "break"
        def attach(widget):
            for name in ("<MouseWheel>","<Button-4>","<Button-5>"):
                widget.bind(name,route,add="+")
            for child in widget.winfo_children():
                if not isinstance(child,tk.Toplevel):
                    attach(child)
        attach(root)

    def _wheel(self,event,view):
        if event.num in (4,5):
            ticks=1 if event.num==4 else -1
        else:
            ticks=event.delta
            if not ticks:
                return "break"
        sideways=bool(event.state & 1)
        magnitude=1 if abs(ticks)<120 else min(12,3*abs(ticks)//120)
        amount=-magnitude if ticks>0 else magnitude
        if sideways:
            view.xview_scroll(amount*2,"units")
        else:
            view.yview_scroll(amount,"units")
            if view is self.log and amount<0 and self.var_autoscroll.get():
                self.var_autoscroll.set(False)
        return "break"

    def _update_headings(self):
        for i,title in enumerate(self._headers):
            key=chr(65+i)
            marker="●" if i in self._column_filters else "▾"
            self.table.heading(key,text=f"{marker}  {key}  {title}")

    def _heading_menu(self,event):
        if self.table.identify_region(event.x,event.y)=="heading":
            col=self.table.identify_column(event.x)
            if col and col!="#0":
                key=str(self.table.column(col,"id"))
                if key in tuple("ABCDEFGHIJKLMNOPQRS"):
                    self._column_menu(ord(key)-65)
        return "break"

    def _column_menu(self,index):
        if self.state!="idle" or not self._rows:
            return
        from collections import Counter
        counts=Counter(core.cell(row,index) for row in self._rows[core.FIRST_DATA_ROW-1:]
                       if core.cell(row,0))
        ordered=sorted(counts,key=str.casefold)
        active=self._column_filters.get(index)
        chosen=set(ordered if active is None else active).intersection(counts)
        popup=tk.Toplevel(self)
        popup.title(f"Filter {chr(65+index)}  •  {self._headers[index]}")
        popup.transient(self)
        popup.configure(bg=PANEL,padx=12,pady=12)
        popup.minsize(350,310)
        popup.columnconfigure(0,weight=1)
        popup.rowconfigure(3,weight=1)
        self._label(popup,"Filter by value",11,WHITE,True).grid(row=0,column=0,sticky="w")
        search=tk.StringVar(master=popup)
        entry=ttk.Entry(popup,textvariable=search)
        entry.grid(row=1,column=0,sticky="ew",pady=8)
        options=tk.Frame(popup,bg=PANEL)
        options.grid(row=2,column=0,sticky="ew",pady=(0,6))
        count=tk.StringVar(master=popup)
        self._label(options,count,9,CYAN).pack(side="right")
        box=tk.Frame(popup,bg=DEEP)
        box.grid(row=3,column=0,sticky="nsew")
        box.grid_columnconfigure(0,weight=1)
        box.grid_rowconfigure(0,weight=1)
        listing=tk.Listbox(box,selectmode="browse",exportselection=False,width=38,height=10,
                           bg=DEEP,fg=WHITE,selectbackground=ACCENT,selectforeground=WHITE,
                           highlightthickness=0,bd=0,font=("Segoe UI",10),activestyle="none")
        y=ttk.Scrollbar(box,orient="vertical",command=listing.yview)
        x=ttk.Scrollbar(box,orient="horizontal",command=listing.xview)
        listing.configure(yscrollcommand=y.set,xscrollcommand=x.set)
        listing.grid(row=0,column=0,sticky="nsew")
        y.grid(row=0,column=1,sticky="ns")
        x.grid(row=1,column=0,sticky="ew")
        actions=tk.Frame(popup,bg=PANEL)
        actions.grid(row=4,column=0,sticky="ew",pady=(10,0))
        shown=[]
        edited=False
        def selection():
            if search.get().strip() and not edited:
                return set(shown)
            return chosen
        def show(*_,reset=False):
            pos=listing.yview()[0]
            query=search.get().strip().casefold()
            shown[:]=[v for v in ordered if query in (v or "(Blank)").casefold()]
            listing.delete(0,"end")
            checked=selection()
            for value in shown:
                label=" ".join(value.split()) or "(Blank)"
                listing.insert("end",f"  {'☑' if value in checked else '☐'}   {label}   ({counts[value]})")
            listing.yview_moveto(0 if reset else pos)
            count.set(f"{len(checked)} selected")
            apply_btn.configure(state="normal" if checked else "disabled")
        def toggle(event):
            nonlocal edited,chosen
            if shown:
                n=listing.nearest(event.y) if event.type==tk.EventType.ButtonPress else listing.index("active")
                if 0<=n<len(shown):
                    chosen=selection()
                    edited=True
                    chosen.symmetric_difference_update([shown[n]])
                    show()
                    listing.activate(n)
                    listing.selection_set(n)
                    listing.focus_set()
            return "break"
        def choose(values):
            nonlocal edited
            edited=True
            chosen.clear()
            chosen.update(values)
            show()
        def finish(values):
            if values is not None and not values:
                return
            if values is None or len(values)==len(ordered):
                self._column_filters.pop(index,None)
            else:
                self._column_filters[index]=frozenset(values)
            popup.destroy()
            self._update_headings()
            self._render_rows()
        self._button(options,"Only shown",lambda:choose(shown)).pack(side="left")
        self._button(options,"None",lambda:choose(())).pack(side="left",padx=4)
        self._button(actions,"Clear column",lambda:finish(None)).pack(side="left")
        apply_btn=self._button(actions,"Apply",lambda:finish(selection()),CYAN,BG)
        apply_btn.pack(side="right")
        self._button(actions,"Cancel",popup.destroy).pack(side="right",padx=6)
        listing.bind("<Button-1>",toggle)
        listing.bind("<space>",toggle)
        popup.bind("<Escape>",lambda e:popup.destroy())
        entry.bind("<Return>",lambda e:finish(selection()))
        search.trace_add("write",lambda *_:show(reset=True))
        self._install_wheel(popup,listing)
        show(reset=True)
        popup.update_idletasks()
        px,py=self.winfo_pointerxy()
        x0=max(0,min(px-18,self.winfo_screenwidth()-popup.winfo_reqwidth()-20))
        y0=max(0,min(py+12,self.winfo_screenheight()-popup.winfo_reqheight()-80))
        popup.geometry(f"+{x0}+{y0}")
        popup.grab_set()
        entry.focus_set()

    def _select_visible(self,event=None):
        items=self.table.get_children()
        if items:
            self.table.selection_set(items)
            self._hint.set(f"{len(items)} selected • Click Use selected rows to apply to the batch")
        return "break"

    def _reset_filters(self):
        self._column_filters.clear()
        self._update_headings()
        self._filter_text.set("")
        self._filter_condition.set("All")

    def _filter_changed(self,*_):
        if self.state=="idle":
            self._render_rows()

    def _render_rows(self):
        self.table.delete(*self.table.get_children())
        query=self._filter_text.get().strip().casefold()
        wanted=self._filter_condition.get()
        total=shown=bad=0
        for n,row in enumerate(self._rows,1):
            if n<core.FIRST_DATA_ROW or not core.cell(row,0):
                continue
            total+=1
            condition=core.cell(row,17).capitalize() or "Pending"
            bad+=int(condition=="Suspected")
            if any(core.cell(row,i) not in allowed for i,allowed in self._column_filters.items()):
                continue
            if wanted!="All" and condition!=wanted:
                continue
            if query and query not in (" ".join([str(n)]+row[:19])).casefold():
                continue
            shown+=1
            self.table.insert("","end",iid=str(n),values=[n]+(row+[""]*19)[:19],
                              tags=(status_tag(core.cell(row,11),condition),))
        self._visible_count.set(f"{shown} / {total} shown   •   {bad} suspected")
        self._value.set("")
        if wanted!="All" or query or self._column_filters:
            keys=", ".join(chr(65+i) for i in sorted(self._column_filters))
            prefix=("Columns "+keys+"  •  ") if keys else ""
            self._hint.set(prefix+"View only  •  Select visible, then Use selected rows to run this list")
        elif not self._dirty:
            self._hint.set("Click a heading to filter • Click a material to copy • Double-click to edit • Shift + wheel scrolls sideways")
        return total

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
        counts=tk.Frame(shell,bg=DEEP,padx=6,pady=2)
        counts.pack(fill="x",pady=(4,0))
        for label,var,color in (("Done",self.var_ok,CYAN),("Failed",self.var_bad,"#ff98aa"),("Left",self.var_left,WHITE)):
            self._label(counts,label,9,MUTED).pack(side="left",padx=(4,3))
            self._label(counts,var,10,color,True).pack(side="left",padx=(0,14))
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
            selected_rows=dict(self._chosen) if self._chosen else None,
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
            "selected_rows":self._chosen,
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
        chosen=data.get("selected_rows")
        if isinstance(chosen,dict) and chosen and all(str(k).isdigit() and isinstance(v,str) for k,v in chosen.items()):
            self._chosen={int(k):v for k,v in chosen.items()}
            self._scope.set(f"CSV rows · {len(chosen)} selected")
        self.var_timeout.set(data.get("timeout", self.var_timeout.get()))
        self.var_stop_after_success.set(data.get("stop_after_success", False))
        self.var_continue.set(data.get("continue_on_error",False))
        self.var_skip_done.set(data.get("skip_done", False))
        self.var_save_screens.set(data.get("save_screens", False))
        self.var_level.set(data.get("level", "INFO"))

    # ---------------------------------------------------------------- actions
    def _resolve_edits(self):
        if not self._dirty:
            return True
        answer=messagebox.askyesnocancel("Unsaved edits","Save changes to the material CSV?\nNo discards your edits.",parent=self)
        if answer is None:
            return False
        if answer:
            return self._save_table()
        self._dirty=False
        self._load_csv_table()
        return True

    def _browse_csv(self):
        if self.state!="idle" or not self._resolve_edits():
            return
        path=filedialog.askopenfilename(title="Select material CSV",initialdir=str(Path(self.var_csv.get()).parent),
                                        filetypes=[("CSV files","*.csv"),("All files","*.*")])
        if path:
            self.var_csv.set(path)
            self._load_csv_table()

    def _load_csv_table(self):
        if self.state!="idle" or not self._resolve_edits():
            return
        self.table.delete(*self.table.get_children())
        self._table_path=None
        self._rows=[]
        self._visible_count.set("")
        self._value.set("")
        self._dirty=False
        self._hint.set("Click a material to copy • Double-click any cell to edit")
        path=Path(self.var_csv.get()).resolve()
        try:
            raw=path.read_bytes()
            rows=list(csv.reader(io.StringIO(raw.decode("utf-8-sig"),newline=""),strict=True))
        except (OSError,UnicodeError,csv.Error) as error:
            self._hint.set("CSV unavailable. Check the path and file format.")
            core.logger.error("Could not read CSV: %s",error)
            return
        if self._filter_file!=path:
            self._column_filters.clear()
            self._filter_file=path
        self._csv_bytes,self._rows,self._table_path=raw,rows,path
        for i in (5,6):
            label=next((core.cell(r,i) for r in reversed(rows[:2]) if core.cell(r,i)),self._titles[i])
            self._headers[i]=label[:40]
        self._update_headings()
        total=self._render_rows()
        core.logger.info("Loaded %d material row(s) from %s.",total,path.name)

    def _cell_at(self,event):
        if self.state!="idle" or self.table.identify_region(event.x,event.y)!="cell":
            return None
        item=self.table.identify_row(event.y)
        column=self.table.identify_column(event.x)
        if not item or not column or column=="#0":
            return None
        key=str(self.table.column(column,"id"))
        if key in tuple("ABCDEFGHIJKLMNOPQRS"):
            return int(item),ord(key)-65

    def _copy_material(self,event):
        target=self._cell_at(event)
        if target:
            n,i=target
            self._value.set(f"{chr(65+i)}{n}    "+core.cell(self._rows[n-1],i))
        if target and target[1]==0:
            value=self._rows[target[0]-1][0].strip()
            self.clipboard_clear()
            self.clipboard_append(value)
            self._hint.set("Copied "+value+(" • Unsaved edits" if self._dirty else ""))

    def _edit_cell(self,event):
        target=self._cell_at(event)
        if not target:
            return
        n,i=target
        row=self._rows[n-1]
        if i==core.TIME_COLUMN:
            self._hint.set("Time taken is recorded automatically during a run.")
            return "break"
        old=row[i] if i<len(row) else ""
        value=simpledialog.askstring(f"Edit {chr(65+i)}{n}",f"Row {n}   •   {self._titles[i]}",
                                     initialvalue=old,parent=self)
        if value is None or value==old:
            return "break"
        value=value.strip()
        try:
            if i==0 and not value:
                raise ValueError("Material cannot be empty.")
            if any(c in value for c in "\r\n\t"):
                raise ValueError("Use a single line without tabs.")
            if i==17:
                value=value.capitalize()
                if value not in ("","Done","Suspected"):
                    raise ValueError("Use Done, Suspected, or leave the condition blank.")
            if i in (2,3):
                value=core.format_sap_weight(value)
        except ValueError as error:
            messagebox.showerror("Invalid value",str(error),parent=self)
            return "break"
        end=19 if any(core.cell(h,18)==core.TIME_HEADER for h in self._rows[:2]) else 18
        if i==0 and any(row[11:end]):
            if not messagebox.askyesno("Change material","Clear progress and recorded time for the new material? The previous material’s progress cannot be transferred.",parent=self):
                return "break"
            row[11:end]=[""]*len(row[11:end])
        elif i>=11 and not messagebox.askyesno("Change recorded status","Editing a status can repeat or skip SAP transactions. Apply this change?",parent=self):
            return "break"
        row.extend([""]*max(0,i+1-len(row)))
        row[i]=value
        self._value.set(f"{chr(65+i)}{n}    "+value)
        self._dirty=True
        if i==0 and self._chosen and n in self._chosen:
            self._chosen[n]=value
        self._render_rows()
        if self.table.exists(str(n)):
            self.table.see(str(n))
            self.table.selection_set(str(n))
            self._value.set(f"{chr(65+i)}{n}    "+value)
        self._hint.set(f"Unsaved edits • Updated {chr(65+i)}{n} • Click Save CSV")
        return "break"

    def _save_table(self):
        if self.state!="idle":
            return False
        if not self._dirty:
            self._hint.set("No unsaved edits")
            return True
        path=self._table_path
        tmp=None
        try:
            if path!=Path(self.var_csv.get()).resolve():
                raise ValueError(f"Restore the original path before saving.\n{path}")
            stream=io.StringIO(newline="")
            csv.writer(stream,lineterminator="\r\n" if b"\r\n" in self._csv_bytes else "\n").writerows(self._rows)
            payload=stream.getvalue().encode("utf-8-sig" if self._csv_bytes.startswith(b"\xef\xbb\xbf") else "utf-8")
            with tempfile.NamedTemporaryFile(dir=path.parent,delete=False,mode="wb") as f:
                tmp=Path(f.name)
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if path.read_bytes()!=self._csv_bytes:
                raise ValueError("CSV changed outside the panel. Copy your edits and reload before saving.")
            os.replace(tmp,path)
            self._csv_bytes=payload
        except (OSError,ValueError,csv.Error) as error:
            messagebox.showerror("CSV not saved",str(error),parent=self)
            return False
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    core.logger.warning("Cannot remove temporary file %s",tmp)
        self._dirty=False
        self._hint.set(f"Saved {path.name} • Double-click a cell to edit")
        return True

    def _toggle_all_codes(self):
        selected=self.var_all_codes.get()
        for var in self.code_vars:
            var.set(selected)

    def _sync_all_codes(self,*_):
        self.var_all_codes.set(all(var.get() for var in self.code_vars))

    def _session_status(self,sessions):
        current=core.session_key(self.var_sap_session.get())
        active=next((item for item in sessions if core.session_key(item)==current),None)
        if not active and len(sessions)==1:
            active=sessions[0]
        self.session_box["values"]=sessions
        self.var_sap_session.set(active or "")
        online=bool(sessions)
        self.var_sap.set("●  Online" if online else "●  Offline")
        self.sap_badge.configure(fg=CYAN if online else "#ff92a7")
        if online and not active:
            self.var_sap.set("●  Online · Select session")

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        if not self._resolve_edits():
            return
        try:
            settings = self._settings_from_ui()
            core.validate_sap_settings(settings)
            if settings.first_row<core.FIRST_DATA_ROW or (settings.last_row and settings.last_row<settings.first_row):
                raise ValueError(f"Start at row {core.FIRST_DATA_ROW} or later. End must be 0 or at least the start row.")
            if settings.screen_timeout<1 or not 1<=self.var_rows_per_page.get()<=50:
                raise ValueError("Enter a positive timeout and 1 to 50 locations per page.")
        except (tk.TclError,ValueError,OSError,csv.Error) as error:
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
            messagebox.showerror("Select SAP session", "Several L1P/200 sessions are open; choose one on Overview.")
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
        self.var_average.set("Average per material  —")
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
            if settings.selected_rows:
                core.logger.info("Explicit CSV rows: %s",sorted(settings.selected_rows))
            summary=core.run(settings,prepared=True,defaults=defult.BatchDefaults())
            result="Stopped" if summary["stopped"] else "Finished"
            result+=f" · {summary['processed']} complete · {summary['failed']} failed"
            if summary.get("corrected"):
                result+=f" · {summary['corrected']} status updates"
        except pyautogui_failsafe_exception() as error:
            problem="Mouse fail-safe triggered. Move the pointer away from the screen corner and check SAP before restarting."
            path=getattr(error,"screenshot_path",None)
            if path:
                problem+="\n\n"+self._error_text(error,path)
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
    def _failure_status(path):
        """Use the actual failure capture. Never read a later material's screen."""
        if not path or not getattr(core,"SAP_WINDOW",None):
            return ""
        try:
            with Image.open(path) as frame:
                patch=core._status_patch(frame,core.SAP_WINDOW)
                if not patch:
                    return ""
                _,strip=patch
                text=core.pytesseract.image_to_string(
                    strip.resize((strip.width*3,strip.height*3)),lang="eng",config="--psm 7",timeout=3)
                return " ".join(text.split())[:420] if any(c.isalpha() for c in text) else ""
        except Exception:
            core.logger.debug("Status bar unavailable in failure screenshot",exc_info=True)
            return ""

    def _error_text(self,error,path):
        context=getattr(error,"row_context",None)
        lines=[]
        if context:
            row,material,transaction=context
            lines.append(f"CSV row {row}   ·   Material {material}   ·   {transaction}")
        status=getattr(self,"_last_failure_status",None)
        sap_text=status[1] if status and path and status[0]==str(path) else self._failure_status(path)
        if sap_text:
            lines.append("SAP status · "+sap_text)
        if not sap_text or str(error).strip() not in (sap_text,"SAP error: "+sap_text):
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
        if not self._resolve_edits():
            return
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
        if kind=="setup_step":
            self._setup_code=data["code"]
        if kind=="failure":
            path=str(data.get("path") or "")
            status=self._failure_status(path)
            active=getattr(core,"ACTIVE_STATUS",None)
            if not status and active and getattr(active,"kind",None) in ("red","yellow"):
                status=active.text
            self._last_failure_status=(path,status)
            if status:
                core.logger.error("SAP status · %s",status)
                reason=data["message"]
                data=dict(data,message="SAP status · "+status+("  |  "+reason if status not in reason else ""))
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
        if kind=="setup_step":
            text=f"{data['code']} · {'Set defaults' if data['save'] else 'Verify defaults'} · {data['index']}/4"
            self.var_current.set(text)
            self.overlay_step.set(text)
        elif kind=="failure":
            key=str(data["row"])
            self.failures[key]=data
            self.var_bad.set(str(len(self.failures)))
            if self.errors.exists(key):
                self.errors.delete(key)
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
                values[12] = status
                if "marks" in data:
                    values[13:18] = data["marks"]
                    values[18] = data.get("condition",values[18])
                    if "duration" in data:
                        values[19:20]=[data["duration"]]
                self.table.item(row, values=values, tags=(status_tag(status,values[18]),))
                self.table.see(row)
        elif kind == "step":
            self.var_step.set(data["text"])
        elif kind == "progress":
            average=data.get("average_seconds")
            self.var_average.set("Average per material  "+(core.duration_text(average) if average is not None else "—"))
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
            self._session_status(data["sessions"])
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
        for control in (self.save_csv_button,self.all_codes_button,*self.code_buttons):
            control.configure(state="disabled" if active else "normal")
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
            try:
                sessions=core.list_sap_windows()
            except Exception:
                sessions=[]
            tess=core.tesseract_status()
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
