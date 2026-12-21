"""tkinter GUI + 진입점: 지역별 최저가 주유소 찾기 (오피넷).

데이터 흐름:
    [새로고침] -> collector (백그라운드 스레드) -> processor.replace_area_prices -> SQLite
    [검색]     -> processor.query_stations (SQLite만 읽음, 오프라인에서도 동작)

지도:
    - ``tkintermapview`` 있음 -> 창 안에 OSM 지도를 바로 표시
    - ``folium`` 있음         -> "지도 열기" 버튼이 대화형 HTML을 만들어 브라우저로 엶
    - 둘 다 없음              -> 브라우저에서 마커가 있는 OpenStreetMap을 엶
지도/네트워크 오류는 모두 잡아서 표시하며, 앱이 멈추지 않음.
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from html import escape
from tkinter import messagebox, ttk
from typing import Any, Callable

import config
from collector import CollectorError, OpinetCollector, SweepResult
from processor import StationRepository, centroid

try:  # 내장 지도 (선택 사항)
    import tkintermapview  # type: ignore[import-untyped]
except Exception:  # noqa: BLE001 — 라이브러리가 없거나 Tk 오류가 나도 무시
    tkintermapview = None

try:  # HTML 지도 (선택 사항)
    import folium  # type: ignore[import-untyped]
except Exception:  # noqa: BLE001
    folium = None


def setup_logging() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(config.DATA_DIR / "app.log", encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


log = logging.getLogger("app")

SORT_OPTIONS: dict[str, tuple[str, bool]] = {
    "가격 낮은 순": ("price", False),
    "가격 높은 순": ("price", True),
    "이름순 (가→하)": ("name", False),
    "이름 역순 (하→가)": ("name", True),
    "가까운 순": ("distance", False),
}
COLUMNS: list[tuple[str, str, int, str]] = [
    # (id, 제목, 너비, 정렬)
    ("rank", "#", 40, "center"),
    ("name", "주유소 이름", 200, "w"),
    ("brand", "상표", 110, "w"),
    ("price", "가격 (원/L)", 90, "e"),
    ("distance", "거리", 90, "e"),
    ("address", "주소", 280, "w"),
]
PALETTE: dict[str, str] = {   # 다크 테마 색상
    "bg": "#14161B", "surface": "#1D2027", "elevated": "#2A2E37", "hover": "#353A45",
    "field": "#262A32", "border": "#323742", "stripe": "#22252D", "select": "#4A3420",
    "text": "#ECEEF2", "muted": "#8E95A3", "accent": "#FF8A3D", "accent_hi": "#FFA463",
    "good": "#3DDC97",
}
DEFAULT_START_AREA = "강남구"   # 앱을 열 때 미리 선택되는 구 (기본 시/도 서울)
COLUMN_SORT = {"name": "name", "price": "price", "distance": "distance"}


def fmt_price(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f}"


def fmt_bool(value: Any) -> str:
    return {1: "있음", 0: "없음", True: "있음", False: "없음"}.get(value, "?")


class GasFinderApp(tk.Tk):
    """메인 창."""

    def __init__(self) -> None:
        super().__init__()
        self.title("최저가 주유소 찾기 — 오피넷")
        self.geometry("1360x880")
        self.minsize(980, 600)

        self.collector = OpinetCollector()
        self.repo = StationRepository(config.DB_PATH)
        self.source = self.collector.source

        self.results: list[dict[str, Any]] = []
        self.district_map: dict[str, str] = {}   # 구 이름 -> 지역 코드
        self.sido_names: dict[str, str] = dict(config.SIDO_CODES)  # 시/도 코드 -> 이름
        self.origin: tuple[float, float] | None = None
        self.origin_label = "지역 중심"
        self.selected: dict[str, Any] | None = None
        self.map_widget: Any = None
        self._markers: list[Any] = []
        self._jobs: queue.Queue[Callable[[], None]] = queue.Queue()

        self._build_ui()
        self.after(100, self._drain_jobs)
        self._initial_pick = True   # 처음 열 때: 구 하나를 자동 선택해 바로 데이터를 보여줌
        self._load_sidos()
        self._load_districts(refresh_if_empty=True)

    # ------------------------------------------------------------- UI

    def _build_ui(self) -> None:
        P = PALETTE
        self.configure(background=P["bg"])

        # Windows 기본 글꼴에는 한글이 없으므로 맑은 고딕 사용
        import tkinter.font as tkfont
        if sys.platform.startswith("win"):
            for font_name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
                tkfont.nametofont(font_name).configure(family="Malgun Gothic")
        self.ui_font = tkfont.nametofont("TkDefaultFont").actual("family")
        f = self.ui_font

        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", background=P["bg"], foreground=P["text"], fieldbackground=P["field"],
                        bordercolor=P["border"], lightcolor=P["border"], darkcolor=P["border"],
                        troughcolor=P["bg"], focuscolor=P["accent"], font=(f, 11))
        style.configure("TFrame", background=P["bg"])
        style.configure("Card.TFrame", background=P["surface"])
        style.configure("TLabel", background=P["bg"], foreground=P["text"])
        style.configure("Card.TLabel", background=P["surface"], foreground=P["text"])
        style.configure("Field.TLabel", background=P["surface"], foreground=P["muted"], font=(f, 10))
        style.configure("CardTitle.TLabel", background=P["surface"], foreground=P["text"],
                        font=(f, 12, "bold"))
        style.configure("Title.TLabel", background=P["bg"], foreground=P["text"], font=(f, 20, "bold"))
        style.configure("Sub.TLabel", background=P["bg"], foreground=P["muted"], font=(f, 11))
        style.configure("Status.TLabel", background=P["bg"], foreground=P["muted"], font=(f, 10))
        style.configure("StatName.TLabel", background=P["surface"], foreground=P["muted"], font=(f, 10))
        style.configure("StatValue.TLabel", background=P["surface"], foreground=P["text"],
                        font=(f, 22, "bold"))
        style.configure("StatGood.TLabel", background=P["surface"], foreground=P["good"],
                        font=(f, 22, "bold"))
        style.configure("StatNote.TLabel", background=P["surface"], foreground=P["muted"], font=(f, 10))
        style.configure("Badge.TLabel", background=P["elevated"], padding=(10, 4), font=(f, 10, "bold"))

        style.configure("TButton", background=P["elevated"], foreground=P["text"], borderwidth=0,
                        padding=(14, 7), font=(f, 11))
        style.map("TButton", background=[("disabled", P["surface"]), ("active", P["hover"])],
                  foreground=[("disabled", P["muted"])])
        style.configure("Accent.TButton", background=P["accent"], foreground="#1A1206",
                        font=(f, 11, "bold"))
        style.map("Accent.TButton", background=[("disabled", P["elevated"]), ("active", P["accent_hi"])],
                  foreground=[("disabled", P["muted"])])

        style.configure("TCombobox", fieldbackground=P["field"], background=P["field"],
                        foreground=P["text"], arrowcolor=P["muted"], padding=5,
                        selectbackground=P["field"], selectforeground=P["text"])
        style.map("TCombobox", fieldbackground=[("readonly", P["field"])],
                  foreground=[("readonly", P["text"])], bordercolor=[("focus", P["accent"])])
        style.configure("TEntry", fieldbackground=P["field"], foreground=P["text"], padding=5,
                        insertcolor=P["text"])
        style.map("TEntry", bordercolor=[("focus", P["accent"])])
        self.option_add("*TCombobox*Listbox.background", P["elevated"])
        self.option_add("*TCombobox*Listbox.foreground", P["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", P["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", "#1A1206")
        self.option_add("*TCombobox*Listbox.font", (f, 11))

        style.configure("TCheckbutton", background=P["surface"], foreground=P["muted"], font=(f, 10),
                        indicatorbackground=P["field"], indicatorforeground=P["accent"])
        style.map("TCheckbutton", background=[("active", P["surface"])],
                  indicatorbackground=[("selected", P["field"])])

        style.configure("Treeview", background=P["surface"], fieldbackground=P["surface"],
                        foreground=P["text"], rowheight=32, borderwidth=0, font=(f, 11))
        style.map("Treeview", background=[("selected", P["select"])],
                  foreground=[("selected", P["text"])])
        style.configure("Treeview.Heading", background=P["elevated"], foreground=P["muted"],
                        borderwidth=0, relief="flat", padding=(6, 8), font=(f, 10, "bold"))
        style.map("Treeview.Heading", background=[("active", P["hover"])])
        style.configure("Vertical.TScrollbar", background=P["elevated"], troughcolor=P["surface"],
                        bordercolor=P["surface"], arrowcolor=P["muted"], gripcount=0)
        style.configure("TPanedwindow", background=P["bg"])
        style.configure("Sash", sashthickness=10, background=P["bg"])

        def card(parent: tk.Misc, title: str | None = None) -> ttk.Frame:
            outer = ttk.Frame(parent, style="Card.TFrame", padding=14)
            if title:
                ttk.Label(outer, text=title, style="CardTitle.TLabel").pack(anchor="w", pady=(0, 8))
            return outer

        # --- 헤더
        header = ttk.Frame(self, padding=(20, 16, 20, 10))
        header.pack(fill="x")
        ttk.Label(header, text="⛽  최저가 주유소 찾기", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="   오피넷 실시간 유가 · 전국 17개 시/도", style="Sub.TLabel") \
            .pack(side="left", pady=(8, 0))
        is_api = self.source == "api"
        self.mode_label = ttk.Label(header, style="Badge.TLabel",
                                    text="● 오피넷 API" if is_api else "● 샘플 데이터 (API 키 없음)",
                                    foreground=P["good"] if is_api else P["accent"])
        self.mode_label.pack(side="right")

        # --- 검색 카드
        bar = card(self)
        bar.pack(fill="x", padx=20)

        def field(col: int, label: str) -> None:
            ttk.Label(bar, text=label, style="Field.TLabel").grid(row=0, column=col, sticky="w",
                                                                  padx=(0, 10), pady=(0, 4))

        field(0, "시/도")
        self.sido_var = tk.StringVar(value=self._sido_label(config.DEFAULT_SIDO))
        self.sido_cb = ttk.Combobox(
            bar, textvariable=self.sido_var, state="readonly", width=11,
            values=[self._sido_label(c) for c in self.sido_names],
        )
        self.sido_cb.grid(row=1, column=0, padx=(0, 10))
        self.sido_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_sido_changed())

        field(1, "구 / 시·군")
        self.gu_var = tk.StringVar()
        self.gu_cb = ttk.Combobox(bar, textvariable=self.gu_var, width=14)
        self.gu_cb.grid(row=1, column=1, padx=(0, 10))
        self.gu_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_area_changed())
        self.gu_cb.bind("<Return>", lambda _e: self._on_area_changed())

        field(2, "동 / 키워드")
        self.dong_var = tk.StringVar()
        dong_entry = ttk.Entry(bar, textvariable=self.dong_var, width=12)
        dong_entry.grid(row=1, column=2, padx=(0, 10))
        dong_entry.bind("<Return>", lambda _e: self.search())

        field(3, "유종")
        self.fuel_var = tk.StringVar(value=config.FUEL_TYPES[config.DEFAULT_FUEL])
        fuel_cb = ttk.Combobox(bar, textvariable=self.fuel_var, state="readonly", width=16,
                               values=list(config.FUEL_TYPES.values()))
        fuel_cb.grid(row=1, column=3, padx=(0, 10))
        fuel_cb.bind("<<ComboboxSelected>>", lambda _e: self.search(auto_refresh=True))

        field(4, "정렬")
        self.sort_var = tk.StringVar(value="가격 낮은 순")
        sort_cb = ttk.Combobox(bar, textvariable=self.sort_var, state="readonly", width=15,
                               values=list(SORT_OPTIONS))
        sort_cb.grid(row=1, column=4, padx=(0, 16))
        sort_cb.bind("<<ComboboxSelected>>", lambda _e: self.search())

        bar.columnconfigure(5, weight=1)
        ttk.Button(bar, text="검색", command=self.search).grid(row=1, column=6, padx=(0, 8))
        self.refresh_btn = ttk.Button(bar, text="⟳  오피넷에서 새로고침", style="Accent.TButton",
                                      command=self.refresh)
        self.refresh_btn.grid(row=1, column=7)
        self.full_scan_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="구 전체 조회 (aroundAll)", variable=self.full_scan_var) \
            .grid(row=0, column=6, columnspan=2, sticky="e", pady=(0, 4))

        # --- 요약 통계
        stats = ttk.Frame(self, padding=(20, 12, 20, 0))
        stats.pack(fill="x")
        self.stat_vars: dict[str, tk.StringVar] = {}
        for i, (key, name, value_style) in enumerate([
            ("min", "최저가", "StatGood.TLabel"), ("avg", "평균가", "StatValue.TLabel"),
            ("max", "최고가", "StatValue.TLabel"), ("count", "주유소", "StatValue.TLabel"),
        ]):
            box = ttk.Frame(stats, style="Card.TFrame", padding=(16, 10))
            box.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 6, 0 if i == 3 else 6))
            stats.columnconfigure(i, weight=1, uniform="stat")
            ttk.Label(box, text=name, style="StatName.TLabel").pack(anchor="w")
            self.stat_vars[key] = tk.StringVar(value="—")
            ttk.Label(box, textvariable=self.stat_vars[key], style=value_style).pack(anchor="w")
            self.stat_vars[key + "_note"] = tk.StringVar(value="")
            ttk.Label(box, textvariable=self.stat_vars[key + "_note"], style="StatNote.TLabel") \
                .pack(anchor="w")

        # --- 메인 영역
        paned = ttk.PanedWindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=20, pady=12)

        left = card(paned, "주유소 목록")
        paned.add(left, weight=3)
        table = ttk.Frame(left, style="Card.TFrame")
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="browse")
        for col, title, width, anchor in COLUMNS:
            self.tree.heading(col, text=title, anchor=anchor if anchor != "e" else "e",
                              command=lambda c=col: self._on_heading(c))
            self.tree.column(col, width=width, anchor=anchor, stretch=col == "address")
        vsb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.tag_configure("odd", background=P["stripe"])
        self.tree.tag_configure("cheapest", foreground=P["good"], font=(f, 11, "bold"))

        right = ttk.Frame(paned)
        paned.add(right, weight=2)

        detail_box = card(right, "상세 정보")
        detail_box.pack(fill="x")
        self.detail = tk.Text(detail_box, height=16, wrap="word", relief="flat", borderwidth=0,
                              highlightthickness=0, background=P["surface"], foreground=P["text"],
                              insertbackground=P["text"], font=(f, 11), padx=2, pady=2,
                              spacing1=2, spacing3=2)
        self.detail.pack(fill="x")
        self.detail.tag_configure("title", font=(f, 16, "bold"), spacing3=4)
        self.detail.tag_configure("muted", foreground=P["muted"])
        self.detail.tag_configure("price", foreground=P["good"], font=(f, 12, "bold"))
        self._set_detail([("표에서 주유소를 선택하면 상세 정보가 표시됩니다.", "muted")])

        btns = ttk.Frame(detail_box, style="Card.TFrame", padding=(0, 10, 0, 0))
        btns.pack(fill="x")
        ttk.Button(btns, text="🗺  브라우저 지도", command=self.open_browser_map).pack(side="left")
        ttk.Button(btns, text="📍  거리 기준점", command=self.set_origin).pack(side="left", padx=6)
        ttk.Button(btns, text="📋  주소 복사", command=self.copy_address).pack(side="left")

        map_box = card(right, "지도")
        map_box.pack(fill="both", expand=True, pady=(12, 0))
        self._build_map(map_box)

        # --- 상태 표시줄
        self.status_var = tk.StringVar(value=f"DB: {config.DB_PATH}")
        ttk.Label(self, textvariable=self.status_var, style="Status.TLabel",
                  padding=(20, 0, 20, 10)).pack(fill="x")

    def _update_stats(self) -> None:
        prices = [r["price"] for r in self.results if r.get("price") is not None]
        self.stat_vars["count"].set(f"{len(self.results)}곳")
        self.stat_vars["count_note"].set(self.gu_var.get() or "")
        if not prices:
            for k in ("min", "avg", "max"):
                self.stat_vars[k].set("—")
                self.stat_vars[k + "_note"].set("")
            return
        low = min(prices)
        cheapest = next(r for r in self.results if r.get("price") == low)
        self.stat_vars["min"].set(f"{low:,.0f}원")
        self.stat_vars["min_note"].set(cheapest["name"])
        self.stat_vars["avg"].set(f"{sum(prices) / len(prices):,.0f}원")
        self.stat_vars["avg_note"].set(config.FUEL_TYPES.get(self._fuel_code(), ""))
        self.stat_vars["max"].set(f"{max(prices):,.0f}원")
        self.stat_vars["max_note"].set(f"최저가와 {max(prices) - low:,.0f}원 차이")

    def _build_map(self, parent: ttk.Frame) -> None:
        if tkintermapview is not None:
            try:
                self.map_widget = tkintermapview.TkinterMapView(parent, corner_radius=0)
                self.map_widget.pack(fill="both", expand=True)
                self.map_widget.set_position(37.5665, 126.9780)
                self.map_widget.set_zoom(12)
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("내장 지도를 초기화하지 못했습니다: %s", exc)
                self.map_widget = None
        hint = ("'tkintermapview'가 설치되지 않아 지도를 창 안에 표시할 수 없습니다.\n"
                "위의 \"브라우저에서 지도 열기\" 버튼을 사용하세요"
                + (" (folium 대화형 지도)." if folium else "."))
        ttk.Label(parent, text=hint, justify="center", style="StatNote.TLabel").pack(expand=True)

    # ------------------------------------------------------------- 유틸리티

    def _sido_label(self, code: str) -> str:
        return f"{self.sido_names.get(code, code)} ({code})"

    def _sido_code(self) -> str:
        return self.sido_var.get().rsplit("(", 1)[-1].rstrip(")")

    def _fuel_code(self) -> str:
        label = self.fuel_var.get()
        return next((k for k, v in config.FUEL_TYPES.items() if v == label), config.DEFAULT_FUEL)

    def _area_code(self) -> str | None:
        """구 입력란의 지역 코드: 목록에서 선택, 이름 입력 (부분 일치) 또는 코드 직접 입력."""
        text = self.gu_var.get().strip()
        if not text:
            return None
        if text in self.district_map:
            return self.district_map[text]
        if text.isdigit():
            return text
        matches = [code for name, code in self.district_map.items() if text in name]
        return matches[0] if len(matches) == 1 else None

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)
        log.info(text)

    def _run_bg(self, work: Callable[[], Any], on_done: Callable[[Any], None],
                on_error: Callable[[Exception], None]) -> None:
        """``work``를 백그라운드 스레드에서 실행. 콜백은 큐를 통해 Tk 스레드로 전달."""
        def runner() -> None:
            try:
                result = work()
                self._jobs.put(lambda: on_done(result))
            except Exception as exc:  # noqa: BLE001
                log.exception("백그라운드 작업 오류")
                self._jobs.put(lambda: on_error(exc))
        threading.Thread(target=runner, daemon=True).start()

    def _drain_jobs(self) -> None:
        try:
            while True:
                self._jobs.get_nowait()()
        except queue.Empty:
            pass
        self.after(100, self._drain_jobs)

    def _show_error(self, title: str, exc: Exception) -> None:
        msg = str(exc) if isinstance(exc, CollectorError) else f"{type(exc).__name__}: {exc}"
        self._set_status(f"오류: {msg}")
        messagebox.showerror(title, f"{msg}\n\nSQLite에 저장된 데이터는 그대로 유지됩니다.")

    # ------------------------------------------------------------- 구 list

    def _load_sidos(self) -> None:
        """시/도 목록: 저장된 목록을 사용하고, API 모드에서는 백그라운드로 오피넷에서 갱신."""
        cached = self.repo.get_districts("", self.source)
        if cached:
            self._apply_sidos({d.area_code: d.name for d in cached})
        if self.source != "api":
            return

        def work() -> dict[str, str]:
            sidos = self.collector.fetch_sidos()
            if sidos:
                self.repo.save_districts(sidos, self.source)
            return {d.area_code: d.name for d in sidos}

        def done(names: dict[str, str]) -> None:
            if names:
                self._apply_sidos(names)

        # 여기서 오류가 나도 앱은 멈추지 않음: config의 17개 시/도 목록을 그대로 사용
        self._run_bg(work, done, lambda e: log.warning("시/도 목록을 불러오지 못했습니다: %s", e))

    def _apply_sidos(self, names: dict[str, str]) -> None:
        current = self._sido_code()
        self.sido_names = dict(sorted(names.items()))
        self.sido_cb.configure(values=[self._sido_label(c) for c in self.sido_names])
        self.sido_var.set(self._sido_label(current if current in self.sido_names
                                           else next(iter(self.sido_names))))

    def _on_sido_changed(self) -> None:
        """시/도 변경: 이전 결과를 지우고 새 구 목록을 불러온 뒤 사용자가 구를 고를 때까지 기다림
        (API 호출 횟수를 아끼기 위해 자동 조회하지 않음)."""
        self.origin, self.origin_label, self.selected = None, "지역 중심", None
        self.results = []
        self._render_table()
        self.gu_var.set("")
        self._load_districts(refresh_if_empty=True)

    def _load_districts(self, refresh_if_empty: bool = False) -> None:
        sido = self._sido_code()
        districts = self.repo.get_districts(sido, self.source)
        self._apply_districts(districts)
        # 샘플 데이터는 코드에 들어 있으므로 항상 다시 불러옴 (예전 DB에는 구가 몇 개뿐일 수 있음)
        if (districts and self.source == "api") or not refresh_if_empty:
            return
        self._set_status(f"{self.sido_names.get(sido, sido)}의 구 목록을 불러오는 중…")

        def work() -> int:
            fetched = self.collector.fetch_districts(sido)
            return self.repo.save_districts(fetched, self.source)

        def done(count: int) -> None:
            self._apply_districts(self.repo.get_districts(sido, self.source))
            self._set_status(f"{self.sido_names.get(sido, sido)}: {count}개 지역을 불러왔습니다. "
                             "구 / 시·군을 선택하세요." if count else "오피넷이 지역을 반환하지 않았습니다.")

        self._run_bg(work, done, lambda e: self._show_error("구 목록을 불러오지 못했습니다", e))

    def _apply_districts(self, districts: list[Any]) -> None:
        self.district_map = {d.name: d.area_code for d in districts}
        names = list(self.district_map)
        self.gu_cb.configure(values=names)
        if self.gu_var.get() and self.gu_var.get() not in self.district_map:
            self.gu_var.set("")
        if self._initial_pick and names:
            self._initial_pick = False
            self.gu_var.set(DEFAULT_START_AREA if DEFAULT_START_AREA in self.district_map else names[0])
            self.after(50, self._on_area_changed)
            return
        if not self.gu_var.get() and not self.results:
            self._set_detail([(f"구 / 시·군을 선택하세요 ({len(names)}개 지역).", "muted")])

    # ------------------------------------------------------------- 검색 / 새로고침

    def _on_area_changed(self) -> None:
        """지역 변경: 이전 기준점 (다른 지역)을 지우고 검색, 데이터가 없으면 자동으로 불러옴."""
        self.origin, self.origin_label, self.selected = None, "지역 중심", None
        self.search(auto_refresh=True)

    def search(self, auto_refresh: bool = False) -> None:
        """SQLite에서 읽음. 한 번도 불러온 적 없는 지역이고 ``auto_refresh``이면 API 호출."""
        area = self._area_code()
        if not area:
            messagebox.showwarning("지역 없음", "구 이름 / 지역 코드를 선택하거나 정확히 입력하세요.")
            return
        fuel = self._fuel_code()
        if auto_refresh and self.repo.last_fetched(area, fuel, self.source) is None:
            self.refresh()
            return
        sort_by, desc = SORT_OPTIONS[self.sort_var.get()]
        self.results = self.repo.query_stations(area, fuel, self.source, dong=self.dong_var.get(),
                                                sort_by=sort_by, descending=desc, origin=self.origin)
        self._render_table()
        fetched = self.repo.last_fetched(area, fuel, self.source)
        when = fetched.replace("T", " ") if fetched else "불러온 적 없음"
        self._set_status(f"주유소 {len(self.results)}곳 · {self.gu_var.get()} · "
                         f"{config.FUEL_TYPES[fuel]} · 갱신: {when} · 거리 기준: {self.origin_label}")

    def refresh(self) -> None:
        """오피넷 호출 (백그라운드), SQLite에 저장한 뒤 SQLite에서 다시 표시."""
        area = self._area_code()
        if not area:
            messagebox.showwarning("지역 없음", "구 이름 / 지역 코드를 선택하거나 정확히 입력하세요.")
            return
        fuel = self._fuel_code()
        # 격자 조회는 주소로 거르기 위해 구 이름이 필요함. 모르는 코드를 입력하면 lowTop10만 사용
        area_name = next((n for n, c in self.district_map.items() if c == area), "")
        full_scan = self.full_scan_var.get() and bool(area_name)
        self.refresh_btn.state(["disabled"])
        self._set_status(f"{area_name or area}의 {config.FUEL_TYPES[fuel]} 가격을 불러오는 중…")

        def progress(msg: str) -> None:
            self._jobs.put(lambda: self.status_var.set(f"{area_name}: {msg}"))

        def work() -> SweepResult | None:
            if not full_scan:
                stations = self.collector.fetch_cheapest(area, fuel)
                self.repo.replace_area_prices(area, fuel, self.source, stations)
                return None
            result = self.collector.fetch_area_full(
                area, area_name, fuel, known_addresses=self.repo.known_addresses(self.source),
                progress=progress)
            for detail in result.details:  # 다음에 detailById를 다시 부르지 않도록 주소 저장
                self.repo.save_detail(detail)
            self.repo.replace_area_prices(area, fuel, self.source, result.stations)
            return result

        def done(result: SweepResult | None) -> None:
            self.refresh_btn.state(["!disabled"])
            self.search()
            if result is not None:
                note = (" · 기준 주유소가 없어 lowTop10 결과를 사용" if result.used_fallback else
                        f" · 지점 {result.grid_points}개 조회, 주소 확인 {result.detail_calls}회, "
                        f"구 밖 주유소 {result.outside_area}곳 제외"
                        + (f", 미확인 {result.unverified}곳" if result.unverified else ""))
                self._set_status(self.status_var.get() + note)

        def fail(exc: Exception) -> None:
            self.refresh_btn.state(["!disabled"])
            self.search()  # 이전 데이터가 있으면 계속 표시
            self._show_error("데이터를 새로고침하지 못했습니다", exc)

        self._run_bg(work, done, fail)

    # ------------------------------------------------------------- 표

    def _render_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.tree.yview_moveto(0)
        cheapest = min((r["price"] for r in self.results if r.get("price") is not None), default=None)
        for i, r in enumerate(self.results, 1):
            dist = "—" if r.get("distance_km") is None else f"{r['distance_km']:.2f} km"
            tags = ("odd",) if i % 2 == 0 else ()
            if r.get("price") == cheapest:
                tags += ("cheapest",)
            self.tree.insert("", "end", iid=r["uni_id"], tags=tags, values=(
                i, r["name"], config.BRANDS.get(r.get("brand") or "", r.get("brand") or ""),
                fmt_price(r.get("price")), dist, r.get("new_address") or r.get("address") or "",
            ))
        self._draw_markers()
        self._update_stats()
        if not self.results:
            self._set_detail([("이 조건에 맞는 데이터가 없습니다. \"오피넷에서 새로고침\"을 누르세요.", "muted")])

    def _on_heading(self, col: str) -> None:
        key = COLUMN_SORT.get(col)
        if not key:
            return
        current, desc = SORT_OPTIONS[self.sort_var.get()]
        desc = not desc if current == key else False
        by_value = {v: k for k, v in SORT_OPTIONS.items()}
        self.sort_var.set(by_value.get((key, desc), by_value[(key, False)]))
        self.search()

    def _on_select(self, _event: Any = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        uni_id = sel[0]
        row = next((r for r in self.results if r["uni_id"] == uni_id), None)
        if row is None:
            return
        self.selected = row
        cached = self.repo.get_station(uni_id, self.source)
        self._render_detail(cached or row, row)
        self._focus_map(row)
        if cached and not cached.get("detail_loaded"):
            self._load_detail(uni_id, row)

    def _load_detail(self, uni_id: str, row: dict[str, Any]) -> None:
        def work() -> bool:
            st = self.collector.fetch_detail(uni_id)
            if st is None:
                return False
            self.repo.save_detail(st)
            return True

        def done(found: bool) -> None:
            if self.selected and self.selected["uni_id"] == uni_id:
                data = self.repo.get_station(uni_id, self.source) or row
                self._render_detail(data, row)
            if not found:
                self._set_status("오피넷이 이 주유소의 상세 정보를 반환하지 않았습니다.")

        def fail(exc: Exception) -> None:
            self._set_status(f"상세 정보를 불러오지 못했습니다 (저장된 데이터 표시 중): {exc}")

        self._run_bg(work, done, fail)

    # ------------------------------------------------------------- 상세 정보

    def _set_detail(self, parts: list[tuple[str, str]]) -> None:
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        for text, tag in parts:
            self.detail.insert("end", text, tag)
        self.detail.configure(state="disabled")

    def _render_detail(self, data: dict[str, Any], row: dict[str, Any]) -> None:
        brand = config.BRANDS.get(data.get("brand") or "", data.get("brand") or "—")
        fuel = self._fuel_code()
        prices = data.get("prices") or {}
        price_lines = "\n".join(
            f"   • {config.FUEL_TYPES.get(code, code)}: {fmt_price(p)} 원/L"
            for code, p in sorted(prices.items())
        ) or f"   • {config.FUEL_TYPES[fuel]}: {fmt_price(row.get('price'))} 원/L"
        loaded = data.get("detail_loaded")
        trade = data.get("trade_date") or ""
        if len(trade) >= 8:
            trade = f"{trade[:4]}-{trade[4:6]}-{trade[6:8]} {trade[9:11]}:{trade[11:13]}".strip(" :")
        parts = [
            (f"{data.get('name', '')}\n", "title"),
            (f"{brand}   ·   오피넷 코드: {data.get('uni_id')}\n\n", "muted"),
            (f"도로명 주소: {data.get('new_address') or '—'}\n", ""),
            (f"지번 주소: {data.get('address') or '—'}\n", ""),
            (f"전화번호: {data.get('tel') or ('불러오는 중…' if not loaded else '—')}\n", ""),
            ("영업시간: 오피넷에서 제공하지 않습니다 — 전화로 확인하세요.\n\n", "muted"),
            ("가격\n", "muted"),
            (f"{price_lines}\n", "price"),
            (f"   갱신: {trade or '—'}\n\n", "muted"),
        ]
        if loaded:
            parts.append((
                f"부가시설: 세차장 {fmt_bool(data.get('car_wash'))} · 경정비 {fmt_bool(data.get('maint'))} · "
                f"편의점 {fmt_bool(data.get('cvs'))} · LPG {fmt_bool(data.get('lpg'))} · "
                f"품질인증 {fmt_bool(data.get('kpetro'))}\n", ""))
        if data.get("lat") is not None:
            dist = row.get("distance_km")
            parts.append((f"좌표: {data['lat']:.5f}, {data['lon']:.5f}"
                          + (f"   ·   {self.origin_label}에서 {dist:.2f} km" if dist is not None else ""),
                          "muted"))
        self._set_detail(parts)

    # ------------------------------------------------------------- 지도

    def _draw_markers(self) -> None:
        if self.map_widget is None:
            return
        try:
            for m in self._markers:
                m.delete()
            self._markers = []
            pts = [r for r in self.results if r.get("lat") is not None]
            for r in pts:
                self._markers.append(self.map_widget.set_marker(
                    r["lat"], r["lon"], text=f"{fmt_price(r.get('price'))}",
                    command=lambda _m, uid=r["uni_id"]: self._select_iid(uid)))
            c = centroid(pts)
            if c:
                self.map_widget.set_position(*c)
                self.map_widget.set_zoom(13)
        except Exception as exc:  # noqa: BLE001
            log.warning("지도 그리기 오류: %s", exc)

    def _select_iid(self, uni_id: str) -> None:
        if self.tree.exists(uni_id):
            self.tree.selection_set(uni_id)
            self.tree.see(uni_id)

    def _focus_map(self, row: dict[str, Any]) -> None:
        if self.map_widget is None or row.get("lat") is None:
            return
        try:
            self.map_widget.set_position(row["lat"], row["lon"])
            self.map_widget.set_zoom(15)
        except Exception as exc:  # noqa: BLE001
            log.warning("지도 이동 오류: %s", exc)

    def open_browser_map(self) -> None:
        """folium 지도를 만들어 열거나 (설치된 경우), 브라우저에서 OpenStreetMap을 엶."""
        pts = [r for r in self.results if r.get("lat") is not None]
        if not pts:
            messagebox.showinfo("지도", "표시할 좌표가 있는 주유소가 없습니다.")
            return
        try:
            if folium is not None:
                center = (self.selected["lat"], self.selected["lon"]) \
                    if self.selected and self.selected.get("lat") is not None else centroid(pts)
                fmap = folium.Map(location=center, zoom_start=14, tiles="OpenStreetMap")
                cheapest = min(r["price"] for r in pts if r.get("price") is not None)
                for r in pts:
                    popup = (f"<b>{escape(r['name'])}</b><br>{fmt_price(r.get('price'))} 원/L"
                             f"<br>{escape(r.get('new_address') or r.get('address') or '')}")
                    color = "green" if r.get("price") == cheapest else (
                        "red" if self.selected and r["uni_id"] == self.selected["uni_id"] else "blue")
                    folium.Marker((r["lat"], r["lon"]), popup=folium.Popup(popup, max_width=260),
                                  tooltip=f"{r['name']} · {fmt_price(r.get('price'))}원",
                                  icon=folium.Icon(color=color, icon="info-sign")).add_to(fmap)
                fmap.save(str(config.MAP_HTML_PATH))
                webbrowser.open(config.MAP_HTML_PATH.resolve().as_uri())
                self._set_status(f"지도를 저장했습니다: {config.MAP_HTML_PATH}")
            else:
                target = self.selected if self.selected and self.selected.get("lat") is not None else pts[0]
                lat, lon = target["lat"], target["lon"]
                webbrowser.open(f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}"
                                f"#map=16/{lat:.6f}/{lon:.6f}")
                self._set_status("OpenStreetMap을 열었습니다 (모든 주유소를 지도에 보려면 'folium'을 설치하세요).")
        except Exception as exc:  # noqa: BLE001
            self._show_error("지도를 열 수 없습니다", exc)

    # ------------------------------------------------------------- 기타 동작

    def set_origin(self) -> None:
        if not self.selected or self.selected.get("lat") is None:
            messagebox.showinfo("기준점", "먼저 좌표가 있는 주유소를 선택하세요.")
            return
        self.origin = (self.selected["lat"], self.selected["lon"])
        self.origin_label = self.selected["name"]
        self.sort_var.set("가까운 순")
        self.search()

    def copy_address(self) -> None:
        if not self.selected:
            return
        self.clipboard_clear()
        self.clipboard_append(self.selected.get("new_address") or self.selected.get("address") or "")
        self._set_status("주소를 복사했습니다.")


def main() -> None:
    setup_logging()
    log.info("시작. DB=%s · mock=%s", config.DB_PATH, not config.has_real_api_key())
    app = GasFinderApp()
    if "--self-test" in sys.argv:
        # 빌드(CI)용: 창을 열고 데이터를 기다린 뒤 결과를 기록하고 스스로 닫음
        def finish() -> None:
            ok = bool(app.results)
            (config.DATA_DIR / "selftest.txt").write_text(
                f"{'OK' if ok else 'FAIL'} {len(app.results)} stations\n", encoding="utf-8")
            app.destroy()
            if not ok:
                sys.exit(1)
        app.after(8000, finish)
    app.mainloop()


if __name__ == "__main__":
    main()
