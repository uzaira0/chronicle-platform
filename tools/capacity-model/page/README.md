# Chronicle storage options

Build the release CLI from the capacity-model crate. Generate the grid using the same binary you will use for the browser parity test.

```sh
capacity-model page-grid GRID_DIR
python3 -I page/build_page.py GRID_DIR SITE_DIR
python3 -I page/build_page.py GRID_DIR EMBEDDED_DIR --embed
```

Use directories under the project’s `.work` folder for build and test output. Serve `SITE_DIR` as static files over HTTP. The embedded build places every grid file in `index.html` and opens directly as a local file. Both builds decode layout data when selected. The CLI evaluates 16,128 studies and derives checks for 16 disk pairs per study.

Run the browser check with the Python environment that provides Playwright.

```sh
python3 -I page/check_page.py /path/to/capacity-model SITE_DIR SCREENSHOT_DIR
python3 -I page/check_page.py /path/to/capacity-model EMBEDDED_DIR SCREENSHOT_DIR --mode embedded --browser webkit
```

The sidecar check starts a loopback file server. The embedded check opens the HTML directly with networking disabled and exercises every study selection. Both compare fresh CLI reports, record desktop and phone screenshots and measure warmed input changes with the detailed report closed.
