#!/usr/bin/env python3
"""
Hillshade to MBTiles Converter
Converts GeoTIFF DEM files to hillshade MBTiles for offline map viewing
"""

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import subprocess
import os
import sys
import tempfile
import shutil
import webbrowser
import atexit
import json
from pathlib import Path
import threading
from PIL import Image, ImageTk

MAX_TILES = 4


# Setup PATH for bundled GDAL (when running as PyInstaller executable)
if getattr(sys, 'frozen', False):
    # Running as compiled executable
    base_path = sys._MEIPASS
    bin_path = os.path.join(base_path, 'bin')
    if os.path.exists(bin_path):
        os.environ['PATH'] = bin_path + os.pathsep + os.environ.get('PATH', '')
        # Windows only: add bin dir to DLL search path
        if hasattr(os, 'add_dll_directory'):
            os.add_dll_directory(bin_path)
    # Set GDAL/PROJ data paths so bundled CLI tools can find their data files
    gdal_data = os.path.join(base_path, 'gdal_data')
    proj_data = os.path.join(base_path, 'proj_data')
    if os.path.isdir(gdal_data):
        os.environ['GDAL_DATA'] = gdal_data
    if os.path.isdir(proj_data):
        os.environ['PROJ_LIB'] = proj_data


class ZoomableImage(tk.Canvas):
    """Canvas showing a PIL image with mouse-wheel zoom (about the cursor) and drag-to-pan.

    Only the visible part of the image is resampled on each redraw, so zooming
    stays quick on large images.
    """
    MAX_ZOOM = 16.0

    def __init__(self, master, image, **kw):
        super().__init__(master, highlightthickness=0, bg="#303030", **kw)
        self.image = image
        self.scale = 1.0
        self.ox = self.oy = 0.0  # image coordinates at the canvas top-left
        self._photo = None
        self._fitted = False
        self._drag = None

        self.bind("<Configure>", self._on_configure)
        self.bind("<ButtonPress-1>", self._drag_start)
        self.bind("<B1-Motion>", self._drag_move)
        self.bind("<Double-Button-1>", lambda e: self.fit())
        self.bind("<MouseWheel>", self._on_wheel)  # Windows / macOS
        self.bind("<Button-4>", lambda e: self.zoom_at(1.25, e.x, e.y))  # Linux
        self.bind("<Button-5>", lambda e: self.zoom_at(0.8, e.x, e.y))

    def min_scale(self):
        cw, ch = max(self.winfo_width(), 1), max(self.winfo_height(), 1)
        return min(cw / self.image.width, ch / self.image.height, 1.0)

    def fit(self):
        cw, ch = max(self.winfo_width(), 1), max(self.winfo_height(), 1)
        self.scale = min(cw / self.image.width, ch / self.image.height)
        self.ox = (self.image.width - cw / self.scale) / 2
        self.oy = (self.image.height - ch / self.scale) / 2
        self.redraw()

    def zoom_at(self, factor, x=None, y=None):
        if x is None:
            x, y = self.winfo_width() / 2, self.winfo_height() / 2
        new = min(max(self.scale * factor, self.min_scale()), self.MAX_ZOOM)
        # keep the image point under (x, y) fixed
        ix, iy = self.ox + x / self.scale, self.oy + y / self.scale
        self.scale = new
        self.ox, self.oy = ix - x / new, iy - y / new
        self.redraw()

    def _on_wheel(self, e):
        if e.delta == 0:
            return
        base = 1.25 if abs(e.delta) >= 120 else 1.08  # macOS sends many small deltas
        self.zoom_at(base if e.delta > 0 else 1 / base, e.x, e.y)

    def _drag_start(self, e):
        self._drag = (e.x, e.y, self.ox, self.oy)

    def _drag_move(self, e):
        if self._drag:
            x0, y0, ox, oy = self._drag
            self.ox = ox - (e.x - x0) / self.scale
            self.oy = oy - (e.y - y0) / self.scale
            self.redraw()

    def _on_configure(self, _):
        if not self._fitted:
            self._fitted = True
            self.fit()
        else:
            self.redraw()

    def redraw(self):
        cw, ch = self.winfo_width(), self.winfo_height()
        if cw < 2 or ch < 2:
            return
        iw, ih = self.image.size
        vw, vh = cw / self.scale, ch / self.scale
        # don't let the image drift fully out of view (centre it if smaller than the canvas)
        self.ox = (iw - vw) / 2 if vw >= iw else min(max(self.ox, 0), iw - vw)
        self.oy = (ih - vh) / 2 if vh >= ih else min(max(self.oy, 0), ih - vh)

        x0, y0 = max(self.ox, 0), max(self.oy, 0)
        x1, y1 = min(self.ox + vw, iw), min(self.oy + vh, ih)
        box = (int(x0), int(y0), min(iw, int(x1) + 1), min(ih, int(y1) + 1))
        crop = self.image.crop(box)
        size = (max(1, round(crop.width * self.scale)), max(1, round(crop.height * self.scale)))
        resample = Image.Resampling.NEAREST if self.scale >= 3 else Image.Resampling.BILINEAR
        self._photo = ImageTk.PhotoImage(crop.resize(size, resample))
        self.delete("all")
        self.create_image((box[0] - self.ox) * self.scale, (box[1] - self.oy) * self.scale,
                          image=self._photo, anchor="nw")


class HillshadeConverter:
    def __init__(self, root):
        self.root = root
        self.root.title("Hillshade to MBTiles Converter")
        self.root.geometry("800x1000")
        
        self.input_path = tk.StringVar()
        self.output_path = tk.StringVar()
        self.z_factor = tk.DoubleVar(value=7.0)
        self.azimuth = tk.DoubleVar(value=315.0)
        self.altitude = tk.DoubleVar(value=45.0)
        self.min_zoom = tk.IntVar(value=10)
        self.max_zoom = tk.IntVar(value=17)
        self.gpx_path = tk.StringVar()
        self.corridor_m = tk.IntVar(value=150)
        self.cell_m = tk.IntVar(value=4)
        self.off_path = tk.BooleanVar(value=True)
        self.is_processing = False
        self.preview_window = None
        self.preview_hillshade_path = None
        self.preview_image = None  # Full-resolution PIL image for export
        self.routed_path = None  # (routed GPX path, DTM it was routed over)
        self._merged = None  # (tile paths + mtimes, merged VRT path)
        self._merge_dir = None
        
        self.create_ui()
        self.check_gdal()
        # Show promotional popup shortly after launch
        self.root.after(800, self.show_promo_popup)
    
    def create_ui(self):
        # Title
        title = ttk.Label(self.root, text="Hillshade to MBTiles Converter", 
                         font=("Arial", 16, "bold"))
        title.pack(pady=10)
        
        # Input file selection
        input_frame = ttk.LabelFrame(self.root, text=f"Input GeoTIFF (DEM) - select up to {MAX_TILES} adjacent tiles to merge", padding=10)
        input_frame.pack(fill="x", padx=10, pady=5)
        
        ttk.Entry(input_frame, textvariable=self.input_path, width=60).pack(side="left", padx=5)
        ttk.Button(input_frame, text="Browse...", command=self.browse_input).pack(side="left")
        
        # Output file selection
        output_frame = ttk.LabelFrame(self.root, text="Output MBTiles", padding=10)
        output_frame.pack(fill="x", padx=10, pady=5)
        
        ttk.Entry(output_frame, textvariable=self.output_path, width=60).pack(side="left", padx=5)
        ttk.Button(output_frame, text="Browse...", command=self.browse_output).pack(side="left")
        
        # Parameters
        params_frame = ttk.LabelFrame(self.root, text="Parameters", padding=10)
        params_frame.pack(fill="x", padx=10, pady=5)
        
        # Z-factor
        ttk.Label(params_frame, text="Z-Factor (vertical exaggeration):").grid(row=0, column=0, sticky="w", pady=5)
        z_scale = ttk.Scale(params_frame, from_=0.1, to=10.0, variable=self.z_factor, 
                           orient="horizontal", length=200)
        z_scale.grid(row=0, column=1, padx=5)
        ttk.Label(params_frame, textvariable=self.z_factor).grid(row=0, column=2)
        
        # Azimuth
        ttk.Label(params_frame, text="Azimuth (light direction):").grid(row=1, column=0, sticky="w", pady=5)
        az_scale = ttk.Scale(params_frame, from_=0, to=360, variable=self.azimuth, 
                            orient="horizontal", length=200)
        az_scale.grid(row=1, column=1, padx=5)
        ttk.Label(params_frame, textvariable=self.azimuth).grid(row=1, column=2)
        
        # Altitude
        ttk.Label(params_frame, text="Altitude (light angle):").grid(row=2, column=0, sticky="w", pady=5)
        alt_scale = ttk.Scale(params_frame, from_=0, to=90, variable=self.altitude, 
                             orient="horizontal", length=200)
        alt_scale.grid(row=2, column=1, padx=5)
        ttk.Label(params_frame, textvariable=self.altitude).grid(row=2, column=2)
        
        # Zoom levels
        zoom_frame = ttk.Frame(params_frame)
        zoom_frame.grid(row=3, column=0, columnspan=3, pady=5, sticky="w")
        
        ttk.Label(zoom_frame, text="Min Zoom:").pack(side="left", padx=5)
        ttk.Spinbox(zoom_frame, from_=0, to=24, textvariable=self.min_zoom, width=5).pack(side="left")
        ttk.Label(zoom_frame, text="Max Zoom:").pack(side="left", padx=(20, 5))
        ttk.Spinbox(zoom_frame, from_=0, to=24, textvariable=self.max_zoom, width=5).pack(side="left")
        
        # Least-cost path between GPX waypoints
        path_frame = ttk.LabelFrame(self.root, text="Quickest Path Between GPX Waypoints (uses the input GeoTIFF above)", padding=10)
        path_frame.pack(fill="x", padx=10, pady=5)

        gpx_row = ttk.Frame(path_frame)
        gpx_row.pack(fill="x")
        ttk.Entry(gpx_row, textvariable=self.gpx_path, width=60).pack(side="left", padx=5)
        ttk.Button(gpx_row, text="Load GPX...", command=self.load_gpx).pack(side="left")

        opts_row = ttk.Frame(path_frame)
        opts_row.pack(fill="x", pady=(8, 0))
        ttk.Label(opts_row, text="Corridor (m each side):").pack(side="left", padx=5)
        ttk.Spinbox(opts_row, from_=50, to=1000, increment=50, textvariable=self.corridor_m, width=6).pack(side="left")
        ttk.Label(opts_row, text="Cell size (m):").pack(side="left", padx=(20, 5))
        ttk.Spinbox(opts_row, from_=1, to=20, textvariable=self.cell_m, width=4).pack(side="left")
        ttk.Checkbutton(opts_row, text="Off-path (60% speed)", variable=self.off_path).pack(side="left", padx=(20, 5))
        self.path_btn = ttk.Button(opts_row, text="Generate Path", command=self.start_path)
        self.path_btn.pack(side="right", padx=5)

        # Progress
        self.progress_var = tk.DoubleVar()
        self.progress = ttk.Progressbar(self.root, variable=self.progress_var, maximum=100)
        self.progress.pack(fill="x", padx=10, pady=10)
        
        # Log output
        log_frame = ttk.LabelFrame(self.root, text="Processing Log", padding=10)
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)
        
        self.log_text = scrolledtext.ScrolledText(log_frame, height=15, wrap=tk.WORD)
        self.log_text.pack(fill="both", expand=True)
        
        # Buttons
        button_frame = ttk.Frame(self.root)
        button_frame.pack(fill="x", padx=10, pady=10)
        
        self.preview_btn = ttk.Button(button_frame, text="Generate Preview", 
                                      command=self.start_preview)
        self.preview_btn.pack(side="left", padx=5)
        
        self.convert_btn = ttk.Button(button_frame, text="Convert to MBTiles", 
                                      command=self.start_conversion, style="Accent.TButton")
        self.convert_btn.pack(side="left", padx=5)
        
        ttk.Button(button_frame, text="Clear Log", command=self.clear_log).pack(side="left", padx=5)
        ttk.Button(button_frame, text="About", command=self.show_promo_popup).pack(side="left", padx=5)
        ttk.Button(button_frame, text="Exit", command=self.root.quit).pack(side="right", padx=5)
    
    def show_promo_popup(self):
        """Show a promotional popup for DetectLogPro and pagetech.co.uk"""
        popup = tk.Toplevel(self.root)
        popup.title("From the Developer")
        popup.geometry("420x320")
        popup.resizable(False, False)
        popup.grab_set()  # Modal

        # Centre relative to main window
        self.root.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - 420) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - 320) // 2
        popup.geometry(f"+{x}+{y}")

        outer = ttk.Frame(popup, padding=20)
        outer.pack(fill="both", expand=True)

        # Header
        ttk.Label(outer, text="Also from PageTech",
                  font=("Arial", 14, "bold")).pack(pady=(0, 4))
        ttk.Separator(outer, orient="horizontal").pack(fill="x", pady=6)

        # DetectLogPro callout
        ttk.Label(outer, text="DetectLogPro",
                  font=("Arial", 13, "bold")).pack()
        ttk.Label(
            outer,
            text=(
                "Professional metal-detector log management for iOS, Android and Deskptops.\n"
                "Record finds, track locations, attach photos, display historic maps and Lidar and\n"
                "export detailed reports — all in one elegant app."
            ),
            justify="center",
            wraplength=360,
            font=("Arial", 11),
        ).pack(pady=8)

        ttk.Separator(outer, orient="horizontal").pack(fill="x", pady=6)

        # Website link
        link = ttk.Label(outer, text="www.pagetech.co.uk",
                         font=("Arial", 11, "underline"),
                         foreground="#0066CC", cursor="hand2")
        link.pack(pady=(0, 12))
        link.bind("<Button-1>",
                  lambda e: webbrowser.open("https://www.pagetech.co.uk"))

        # Buttons
        btn_frame = ttk.Frame(outer)
        btn_frame.pack()
        ttk.Button(btn_frame, text="Visit Website",
                   command=lambda: webbrowser.open("https://www.pagetech.co.uk")).pack(side="left", padx=6)
        ttk.Button(btn_frame, text="Close",
                   command=popup.destroy).pack(side="left", padx=6)

    def check_gdal(self):
        """Check if GDAL is available and add Homebrew paths if needed"""
        # Common GDAL installation paths
        possible_gdaldem_paths = [
            '/opt/homebrew/bin/gdaldem',  # Apple Silicon
            '/usr/local/bin/gdaldem',     # Intel Mac
            '/opt/homebrew/opt/gdal/bin/gdaldem',
            '/usr/local/opt/gdal/bin/gdaldem',
            'gdaldem'  # Try system PATH as fallback
        ]
        
        # Find the first working gdaldem
        for path in possible_gdaldem_paths:
            try:
                # For absolute paths, check if file exists first
                if path.startswith('/') and not os.path.exists(path):
                    continue
                    
                result = subprocess.run([path, '--version'], 
                                      capture_output=True, text=True, timeout=5)
                # Check if output contains "GDAL" (check both stdout and stderr)
                output = result.stdout + result.stderr
                if result.returncode == 0 or "GDAL" in output or result.returncode == 1:
                    # Update PATH to include this directory
                    if path.startswith('/'):
                        gdal_dir = os.path.dirname(os.path.abspath(path))
                        if gdal_dir not in os.environ.get('PATH', ''):
                            os.environ['PATH'] = gdal_dir + os.pathsep + os.environ.get('PATH', '')
                    
                    version_text = output.strip() if output.strip() else "GDAL"
                    self.log(f"✓ GDAL found: {version_text}")
                    self.log(f"  Using: {path}")
                    return
                    
            except FileNotFoundError:
                # Command not found, try next path
                continue
            except Exception as e:
                continue
        
        # GDAL not found
        self.log("⚠ GDAL not found in common locations")
        messagebox.showwarning("GDAL Not Found", 
            "GDAL is required but not found.\n\n"
            "Please install GDAL:\n"
            "  macOS: brew install gdal\n"
            "  Windows: Download from gisinternals.com\n"
            "  Linux: sudo apt install gdal-bin\n\n"
            "After installing, restart the application.")
    
    def browse_input(self):
        filenames = filedialog.askopenfilenames(
            title=f"Select Input GeoTIFF (up to {MAX_TILES} adjacent tiles)",
            filetypes=[("GeoTIFF files", "*.tif *.tiff"), ("All files", "*.*")]
        )
        if not filenames:
            return
        if len(filenames) > MAX_TILES:
            messagebox.showerror("Too many tiles",
                                 f"Select at most {MAX_TILES} tiles (you chose {len(filenames)}).")
            return
        self.input_path.set(self.TILE_SEP.join(filenames))
        if len(filenames) > 1:
            try:
                self.resolve_input()
                self.log(f"Merging {len(filenames)} adjacent tiles into one image.")
            except ValueError as e:
                messagebox.showerror("Tiles cannot be merged", str(e))
        # Auto-generate output path
        output = Path(filenames[0]).with_suffix('.mbtiles')
        suffix = '_merged_hillshade.mbtiles' if len(filenames) > 1 else '_hillshade.mbtiles'
        output = output.with_name(output.stem + suffix)
        self.output_path.set(str(output))

    TILE_SEP = "; "

    def input_files(self):
        """The input tile paths currently in the entry box."""
        return [f.strip() for f in self.input_path.get().split(";") if f.strip()]

    def resolve_input(self):
        """Path of the single raster to process: the tile itself, or a merged VRT.

        Raises ValueError with a user-facing message if the tiles can't be merged.
        """
        files = self.input_files()
        if not files:
            raise ValueError("Please select an input GeoTIFF")
        if len(files) == 1:
            return files[0]
        if len(files) > MAX_TILES:
            raise ValueError(f"At most {MAX_TILES} tiles can be merged (got {len(files)}).")
        for f in files:
            if not os.path.isfile(f):
                raise ValueError(f"File not found:\n{f}")
        if len(set(os.path.abspath(f) for f in files)) != len(files):
            raise ValueError("The same tile has been selected more than once.")

        key = tuple((f, os.path.getmtime(f)) for f in files)
        if self._merged and self._merged[0] == key and os.path.exists(self._merged[1]):
            return self._merged[1]

        self.check_tiles_adjacent(files)

        if self._merge_dir is None:
            self._merge_dir = tempfile.mkdtemp(prefix='hillshade_merge_')
            atexit.register(shutil.rmtree, self._merge_dir, True)
        vrt = os.path.join(self._merge_dir, f'merged_{len(os.listdir(self._merge_dir))}.vrt')
        result = subprocess.run(['gdalbuildvrt', vrt] + files, capture_output=True, text=True)
        if result.returncode != 0:
            raise ValueError(f"Could not merge tiles:\n{result.stderr.strip() or result.stdout.strip()}")
        self._merged = (key, vrt)
        return vrt

    @staticmethod
    def check_tiles_adjacent(files):
        """Raise ValueError unless the tiles share a grid and form one edge-connected block."""
        infos = []
        for f in files:
            r = subprocess.run(['gdalinfo', '-json', f], capture_output=True, text=True)
            if r.returncode != 0:
                raise ValueError(f"Could not read {os.path.basename(f)}:\n{r.stderr.strip()}")
            d = json.loads(r.stdout)
            gt = d.get('geoTransform')
            if not gt:
                raise ValueError(f"{os.path.basename(f)} has no georeferencing.")
            if gt[2] != 0 or gt[4] != 0:
                raise ValueError(f"{os.path.basename(f)} is rotated; rotated rasters can't be merged.")
            w, h = d['size']
            x0, y0, px, py = gt[0], gt[3], gt[1], gt[5]
            x1, y1 = x0 + w * px, y0 + h * py
            infos.append({
                'name': os.path.basename(f),
                'wkt': (d.get('coordinateSystem') or {}).get('wkt', ''),
                'res': (abs(px), abs(py)),
                'box': (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)),
            })

        ref = infos[0]
        for i in infos[1:]:
            if i['wkt'] != ref['wkt']:
                raise ValueError(f"{i['name']} uses a different coordinate system to {ref['name']}.")
            if (abs(i['res'][0] - ref['res'][0]) > 1e-9 * ref['res'][0]
                    or abs(i['res'][1] - ref['res'][1]) > 1e-9 * ref['res'][1]):
                raise ValueError(f"{i['name']} has a different resolution to {ref['name']} "
                                 f"({i['res'][0]:g} vs {ref['res'][0]:g}).")

        tol = min(ref['res']) / 2

        def relation(a, b):
            """'overlap', 'edge' (shares an edge), or None."""
            ox = min(a[2], b[2]) - max(a[0], b[0])
            oy = min(a[3], b[3]) - max(a[1], b[1])
            if ox > tol and oy > tol:
                return 'overlap'
            if (abs(ox) <= tol and oy > tol) or (abs(oy) <= tol and ox > tol):
                return 'edge'
            return None

        n = len(infos)
        links = {i: set() for i in range(n)}
        for i in range(n):
            for j in range(i + 1, n):
                rel = relation(infos[i]['box'], infos[j]['box'])
                if rel == 'overlap':
                    raise ValueError(f"{infos[i]['name']} and {infos[j]['name']} overlap. "
                                     "Select tiles that sit side by side without overlapping.")
                if rel == 'edge':
                    links[i].add(j)
                    links[j].add(i)

        seen, stack = {0}, [0]
        while stack:
            for j in links[stack.pop()] - seen:
                seen.add(j)
                stack.append(j)
        if len(seen) != n:
            apart = ", ".join(infos[i]['name'] for i in range(n) if i not in seen)
            raise ValueError(f"These tiles are not adjacent to the others: {apart}\n\n"
                             "Tiles must share an edge (touching only at a corner doesn't count).")
    
    def browse_output(self):
        filename = filedialog.asksaveasfilename(
            title="Save MBTiles As",
            defaultextension=".mbtiles",
            filetypes=[("MBTiles files", "*.mbtiles"), ("All files", "*.*")]
        )
        if filename:
            self.output_path.set(filename)
    
    def load_gpx(self):
        filename = filedialog.askopenfilename(
            title="Select GPX with waypoints",
            filetypes=[("GPX files", "*.gpx"), ("All files", "*.*")]
        )
        if not filename:
            return
        self.gpx_path.set(filename)
        try:
            import path_router
            count = len(path_router.read_waypoints(filename))
            self.log(f"Loaded GPX: {filename} ({count} waypoints)")
            if count < 2:
                messagebox.showwarning("GPX", "This GPX has fewer than two waypoints.")
        except ImportError as e:
            self.log(f"Loaded GPX: {filename}")
            self.log(f"Path routing is unavailable: {e}")
        except Exception as e:
            messagebox.showerror("Error", f"Could not read GPX:\n{e}")

    def start_path(self):
        """Start path generation in background thread"""
        if self.is_processing:
            return
        try:
            self.resolve_input()
        except ValueError as e:
            messagebox.showerror("Input GeoTIFF", str(e))
            return
        if not self.gpx_path.get():
            messagebox.showerror("Error", "Please load a GPX file first")
            return
        try:
            import path_router  # noqa: F401
        except ImportError as e:
            messagebox.showerror(
                "Missing dependency",
                f"Path routing needs extra Python packages:\n{e}\n\n"
                "Install them with: pip install -r requirements.txt")
            return

        gpx_in = self.gpx_path.get()
        gpx_out = filedialog.asksaveasfilename(
            title="Save routed paths as",
            initialdir=os.path.dirname(gpx_in),
            initialfile=Path(gpx_in).stem + "_routed.gpx",
            defaultextension=".gpx",
            filetypes=[("GPX files", "*.gpx"), ("All files", "*.*")]
        )
        if not gpx_out:
            return
        if os.path.abspath(gpx_out) == os.path.abspath(gpx_in):
            messagebox.showerror("Error", "Choose a different file name so the original GPX isn't overwritten.")
            return

        self.is_processing = True
        self.path_btn.config(state="disabled")
        self.preview_btn.config(state="disabled")
        self.convert_btn.config(state="disabled")
        self.progress.config(mode="indeterminate")
        self.progress.start(15)

        thread = threading.Thread(target=self.generate_path, args=(gpx_out,))
        thread.daemon = True
        thread.start()

    def generate_path(self, gpx_out):
        try:
            import path_router
            gpx_in = self.gpx_path.get()
            self.log("\nGenerating quickest uphill path between every pair of waypoints "
                     "(Tobler's hiking function)...")
            legs = path_router.generate_path(
                self.resolve_input(),
                gpx_in,
                gpx_out,
                log=self.log,
                corridor=float(self.corridor_m.get()),
                cell_m=float(self.cell_m.get()),
                off_path=0.6 if self.off_path.get() else 1.0,
            )
            self.routed_path = (gpx_out, self.input_path.get())
            summary = "\n".join(f"{label}: {sec / 60:.1f} min" for label, sec in legs)
            self.log(f"✓ Generated {len(legs)} paths")
            self.log(f"Path saved to: {gpx_out}")
            messagebox.showinfo(
                "Paths generated",
                f"{len(legs)} uphill paths (estimated walking time):\n{summary}"
                f"\n\nSaved to:\n{gpx_out}")
        except Exception as e:
            self.log(f"\n✗ ERROR: {str(e)}")
            messagebox.showerror("Error", f"Path generation failed:\n{str(e)}")
        finally:
            self.progress.stop()
            self.progress.config(mode="determinate")
            self.progress_var.set(0)
            self.is_processing = False
            self.path_btn.config(state="normal")
            self.preview_btn.config(state="normal")
            self.convert_btn.config(state="normal")

    def log(self, message):
        """Add message to log"""
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)
        self.root.update_idletasks()
    
    def clear_log(self):
        self.log_text.delete(1.0, tk.END)
    
    def start_preview(self):
        """Start preview generation in background thread"""
        if self.is_processing:
            return
        
        try:
            self.resolve_input()
        except ValueError as e:
            messagebox.showerror("Input GeoTIFF", str(e))
            return
        
        self.is_processing = True
        self.preview_btn.config(state="disabled")
        self.convert_btn.config(state="disabled")
        self.progress_var.set(0)
        
        thread = threading.Thread(target=self.generate_preview)
        thread.daemon = True
        thread.start()
    
    def generate_preview(self):
        """Generate hillshade preview"""
        temp_dir = None
        try:
            temp_dir = tempfile.mkdtemp(prefix='hillshade_preview_')
            self.log("\nGenerating hillshade preview...")
            
            hillshade_path = os.path.join(temp_dir, 'hillshade_preview.tif')
            self.preview_hillshade_path = hillshade_path
            
            self.progress_var.set(50)
            self.run_command([
                'gdaldem', 'hillshade',
                self.resolve_input(),
                hillshade_path,
                '-z', str(self.z_factor.get()),
                '-az', str(self.azimuth.get()),
                '-alt', str(self.altitude.get()),
                '-compute_edges'
            ])
            
            self.progress_var.set(100)
            self.log("✓ Preview generated successfully!")
            
            # Show preview window
            self.show_preview_window(hillshade_path)
            
        except Exception as e:
            self.log(f"\n✗ ERROR: {str(e)}")
            messagebox.showerror("Error", f"Preview generation failed:\n{str(e)}")
        finally:
            self.is_processing = False
            self.preview_btn.config(state="normal")
            self.convert_btn.config(state="normal")
    
    def show_preview_window(self, hillshade_path):
        """Display the hillshade preview in a new window"""
        if self.preview_window and self.preview_window.winfo_exists():
            self.preview_window.destroy()
        
        self.preview_window = tk.Toplevel(self.root)
        self.preview_window.title("Hillshade Preview")
        self.preview_window.geometry("900x850")
        
        # Read and display the hillshade using PIL
        try:
            # Use gdal_translate to convert to PNG first for easier reading
            temp_png = hillshade_path.replace('.tif', '_preview.png')
            subprocess.run([
                'gdal_translate',
                '-of', 'PNG',
                '-scale',
                hillshade_path,
                temp_png
            ], check=True, capture_output=True)
            
            # Open with PIL
            img = Image.open(temp_png)
            img.load()
            width, height = img.size
            img, route_drawn = self.overlay_route(img, hillshade_path)
            self.preview_image = img.copy()  # Save full-res copy for export
            
            # Bottom controls are packed first so they keep their space when resized
            btn_frame = ttk.Frame(self.preview_window)
            btn_frame.pack(side="bottom", pady=10)
            info_label = ttk.Label(self.preview_window, font=("Arial", 10), justify="center")
            info_label.pack(side="bottom", pady=5)

            viewer = ZoomableImage(self.preview_window, img)
            viewer.pack(side="top", fill="both", expand=True, padx=10, pady=10)
            self.preview_window.minsize(500, 450)
            
            # Clean up temp PNG
            try:
                os.remove(temp_png)
            except:
                pass
            
            # Info label
            info_text = (f"Size: {width} x {height} pixels\n"
                        f"Z-Factor: {self.z_factor.get()}, "
                        f"Azimuth: {self.azimuth.get()}°, "
                        f"Altitude: {self.altitude.get()}°")
            if route_drawn:
                info_text += "\nRoute overlay: red lines, waypoints in yellow"
            info_text += "\nScroll to zoom, drag to pan, double-click to fit"
            info_label.config(text=info_text)
            
            # Buttons
            ttk.Button(btn_frame, text="Zoom +",
                      command=lambda: viewer.zoom_at(1.5)).pack(side="left", padx=5)
            ttk.Button(btn_frame, text="Zoom -",
                      command=lambda: viewer.zoom_at(1 / 1.5)).pack(side="left", padx=5)
            ttk.Button(btn_frame, text="Fit",
                      command=viewer.fit).pack(side="left", padx=5)
            ttk.Button(btn_frame, text="Regenerate with New Parameters", 
                      command=lambda: [self.preview_window.destroy(), self.start_preview()]).pack(side="left", padx=5)
            ttk.Button(btn_frame, text="Export PNG", 
                      command=self.export_preview_png).pack(side="left", padx=5)
            ttk.Button(btn_frame, text="Close", 
                      command=self.preview_window.destroy).pack(side="left", padx=5)
            
        except Exception as e:
            messagebox.showerror("Error", f"Failed to display preview:\n{str(e)}")
            if self.preview_window and self.preview_window.winfo_exists():
                self.preview_window.destroy()
    
    def overlay_route(self, img, hillshade_path):
        """Draw the generated route on the preview, if one exists for this DTM.

        Returns (image, drawn). The hillshade shares the DTM's grid, so route
        coordinates map straight onto its pixels.
        """
        if not self.routed_path:
            return img, False
        gpx_out, routed_tif = self.routed_path
        if routed_tif != self.input_path.get() or not os.path.exists(gpx_out):
            return img, False
        try:
            import path_router
            import rasterio
            from PIL import ImageDraw

            tracks, waypoints = path_router.read_route_osgb(gpx_out)
            tracks = [t for t in tracks if len(t) >= 2]
            if not tracks:
                return img, False
            with rasterio.open(hillshade_path) as src:
                inv = ~src.transform
            to_px = lambda p: tuple(inv * p)

            img = img.convert("RGB")
            draw = ImageDraw.Draw(img)
            line_w = max(2, round(max(img.size) / 400))
            for track in tracks:
                draw.line([to_px(p) for p in track], fill=(255, 0, 0), width=line_w, joint="curve")
            r = line_w * 2
            for p in waypoints:
                x, y = to_px(p)
                draw.ellipse([x - r, y - r, x + r, y + r],
                             fill=(255, 220, 0), outline=(0, 0, 0))
            return img, True
        except Exception as e:
            self.log(f"Could not draw route on preview: {e}")
            return img, False

    def export_preview_png(self):
        """Save the current preview image as a PNG file"""
        if self.preview_image is None:
            messagebox.showerror("Error", "No preview image available to export")
            return

        # Suggest a filename based on the input file
        files = self.input_files()
        input_file = files[0] if files else ""
        default_name = (Path(input_file).stem + "_hillshade_preview.png") if input_file else "hillshade_preview.png"
        default_dir = str(Path(input_file).parent) if input_file else str(Path.home())

        save_path = filedialog.asksaveasfilename(
            title="Export Preview PNG",
            initialdir=default_dir,
            initialfile=default_name,
            defaultextension=".png",
            filetypes=[("PNG files", "*.png"), ("All files", "*.*")]
        )

        if not save_path:
            return

        try:
            self.preview_image.save(save_path, format="PNG")
            self.log(f"✓ Preview exported to: {save_path}")
            messagebox.showinfo("Exported", f"Preview saved to:\n{save_path}")
        except Exception as e:
            self.log(f"✗ Export failed: {e}")
            messagebox.showerror("Export Failed", f"Could not save PNG:\n{e}")

    def start_conversion(self):
        """Start conversion in background thread"""
        if self.is_processing:
            return
        
        if not self.output_path.get():
            messagebox.showerror("Error", "Please select input and output files")
            return
        try:
            self.resolve_input()
        except ValueError as e:
            messagebox.showerror("Input GeoTIFF", str(e))
            return
        
        self.is_processing = True
        self.convert_btn.config(state="disabled")
        self.progress_var.set(0)
        
        thread = threading.Thread(target=self.convert)
        thread.daemon = True
        thread.start()
    
    def convert(self):
        """Perform the conversion"""
        try:
            # Ensure output directory exists and is writable
            output_path = self.output_path.get()
            output_dir = os.path.dirname(output_path)
            
            if output_dir and not os.path.exists(output_dir):
                self.log(f"Creating output directory: {output_dir}")
                os.makedirs(output_dir, exist_ok=True)
            
            # Check if we can write to the output location
            if output_dir:
                test_file = os.path.join(output_dir, '.write_test')
                try:
                    with open(test_file, 'w') as f:
                        f.write('test')
                    os.remove(test_file)
                except (PermissionError, OSError) as e:
                    raise PermissionError(
                        f"Cannot write to directory: {output_dir}\n"
                        f"Error: {e}\n\n"
                        f"This directory may have restricted permissions.\n"
                        f"Try saving to a different location like:\n"
                        f"  • Desktop\n"
                        f"  • Documents\n"
                        f"  • A folder you created"
                    )
            
            # Remove existing output file if present
            if os.path.exists(output_path):
                self.log(f"Removing existing file: {output_path}")
                try:
                    os.remove(output_path)
                except OSError as e:
                    raise PermissionError(f"Cannot remove existing file: {output_path}\nError: {e}")

            
            temp_dir = tempfile.mkdtemp(prefix='hillshade_')
            self.log(f"Created temporary directory: {temp_dir}")
            
            # Step 1: Generate hillshade
            self.progress_var.set(10)
            self.log("\nStep 1/4: Analyzing input and generating hillshade...")
            
            # Check input resolution to understand appropriate zoom levels
            self.log("\nInput file information:")
            self.run_command(['gdalinfo', self.resolve_input()])
            self.log("")
            
            hillshade_path = os.path.join(temp_dir, 'hillshade_raw.tif')
            self.run_command([
                'gdaldem', 'hillshade',
                self.resolve_input(),
                hillshade_path,
                '-z', str(self.z_factor.get()),
                '-az', str(self.azimuth.get()),
                '-alt', str(self.altitude.get()),
                '-compute_edges'
            ])
            
            # Convert to explicit greyscale to ensure no color tinting
            self.log("\nConverting to greyscale...")
            greyscale_path = os.path.join(temp_dir, 'hillshade_grey.tif')
            self.run_command([
                'gdal_translate',
                '-ot', 'Byte',
                '-co', 'PHOTOMETRIC=MINISBLACK',
                hillshade_path,
                greyscale_path
            ])
            hillshade_path = greyscale_path
            
            # Step 2: Warp to Web Mercator
            self.progress_var.set(30)
            self.log("\nStep 2/4: Reprojecting to Web Mercator EPSG:3857...")
            warped_path = os.path.join(temp_dir, 'hillshade_mercator.tif')
            self.run_command([
                'gdalwarp',
                '-t_srs', 'EPSG:3857',
                '-r', 'bilinear',
                '-dstalpha',  # areas outside the source footprint become transparent
                '-co', 'TILED=YES',
                '-co', 'COMPRESS=DEFLATE',
                hillshade_path,
                warped_path
            ])

            # Write explicit RGBA (grey copied to R, G and B, plus alpha) so
            # viewers that read the first band as red still see the full image
            self.log("\nExpanding to RGBA...")
            rgba_path = os.path.join(temp_dir, 'hillshade_rgba.tif')
            self.run_command([
                'gdal_translate',
                '-b', '1', '-b', '1', '-b', '1', '-b', '2',
                '-co', 'COMPRESS=DEFLATE',
                warped_path,
                rgba_path
            ])
            warped_path = rgba_path
            
           # Step 3: Convert to MBTiles with proper zoom levels
            self.progress_var.set(60)
            self.log("\nStep 3/4: Converting to MBTiles format...")
            self.log(f"Zoom levels: {self.min_zoom.get()} to {self.max_zoom.get()}")
            self.log("")
            self.log("IMPORTANT: Using UPPER zoom strategy to create tiles at all zoom levels.")
            self.log("Tiles may appear stretched at higher zoom if input resolution is insufficient.")
            self.log("")
            
            # Calculate the zoom level span for overview generation
            zoom_span = self.max_zoom.get() - self.min_zoom.get()
            
            self.run_command([
                'gdal_translate',
                '-of', 'MBTiles',
                '-co', 'TILE_FORMAT=PNG',
                '-co', 'RESAMPLING=AVERAGE',
                '-co', f'MINZOOM={self.min_zoom.get()}',
                '-co', f'MAXZOOM={self.max_zoom.get()}',
                '-co', 'ZOOM_LEVEL_STRATEGY=UPPER',
                warped_path,
                self.output_path.get()
            ])
            
            # Step 4: Verify output
            self.progress_var.set(90)
            self.log("\nStep 4/4: Verifying MBTiles output...")
            self.log("Checking zoom levels in generated MBTiles...")
            
            # Query the MBTiles to show what zoom levels were created
            try:
                import sqlite3
                conn = sqlite3.connect(self.output_path.get())
                cursor = conn.cursor()
                cursor.execute("SELECT DISTINCT zoom_level FROM tiles ORDER BY zoom_level")
                zoom_levels = [row[0] for row in cursor.fetchall()]
                conn.close()
                self.log(f"Created tiles at zoom levels: {zoom_levels}")
                
                if len(zoom_levels) < zoom_span + 1:
                    self.log("WARNING: Not all zoom levels have tiles. This may cause visibility issues.")
                    self.log("Try using a higher resolution input file or reducing MAXZOOM.")
            except Exception as e:
                self.log(f"Could not verify zoom levels: {e}")
            
            # Cleanup
            self.log("\nCleaning up temporary files...")
            shutil.rmtree(temp_dir)
            
            self.progress_var.set(100)
            self.log("\n✓ Conversion complete!")
            self.log(f"Output saved to: {self.output_path.get()}")
            
            messagebox.showinfo("Success", 
                f"Hillshade conversion completed successfully!\n\n"
                f"Output: {self.output_path.get()}")
            
        except Exception as e:
            self.log(f"\n✗ ERROR: {str(e)}")
            messagebox.showerror("Error", f"Conversion failed:\n{str(e)}")
        finally:
            self.is_processing = False
            self.convert_btn.config(state="normal")
    
    def run_command(self, cmd):
        """Run a command and log output"""
        self.log(f"Running: {' '.join(cmd)}")
        
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )
        
        for line in process.stdout:
            line = line.strip()
            if line:
                self.log(line)
        
        process.wait()
        
        if process.returncode != 0:
            raise RuntimeError(f"Command failed with exit code {process.returncode}")

def main():
    root = tk.Tk()
    
    # Style
    style = ttk.Style()
    style.theme_use('aqua' if sys.platform == 'darwin' else 'clam')
    
    app = HillshadeConverter(root)
    root.mainloop()

if __name__ == '__main__':
    main()
