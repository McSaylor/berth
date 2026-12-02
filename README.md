# Berth

Save which apps were on which Omarchy workspace, then open them there again. Hyprland's dwindle layout places the windows.

```bash
uv sync
.venv/bin/berth save coding
.venv/bin/berth restore coding
.venv/bin/berth check coding
.venv/bin/berth list
.venv/bin/berth rename coding writing
.venv/bin/berth delete coding
```

`check` prints whether that profile can be restored and does not launch or move anything. `list` prints the profile names in `~/.config/omarchy/berth/`.

The bar button is `omarchy-plugin/`. It lists those profiles and saves the focused workspace or the focused monitor as a desk. Choosing a profile restores it when that workspace is empty, or when a desk has no windows on its saved workspaces. A layout that already matches is left alone. A workspace that is only missing windows waits for Open missing windows. Copy it into place and enable it:

```bash
mkdir -p ~/.config/omarchy/plugins/berth
cp -a omarchy-plugin/. ~/.config/omarchy/plugins/berth/
omarchy plugin enable berth
```

That adds the `berth` widget to the bar. The widget runs `berth` from `PATH`. Shutdown, restart, and login restore are not in this widget.

`save` records one workspace, or a desk with `--desk`. `restore` opens a workspace on its saved id, or on `--into`. A launch is pinned with Hyprland's exec workspace rule (`<id> silent`). Tiled windows store the dwindle tree: each split is `right` or `bottom`, plus the ratio Super+right-drag sets. `1.0` is even.

A Chromium window stores its http and https tabs and is reopened with `--new-window`. Pixel geometry is not stored.
