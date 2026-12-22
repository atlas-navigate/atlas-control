# 35 — The browser that shows Atlas's page on a NOMAD handheld (nomad_view.py).
# One exact build, checked against its hash. After this it needs no Internet.
section "Browser for NOMAD"

# The build that playwright==1.66.0 (requirements.txt) is made for.
VIEW_BUILD="160.0.8195.19"
VIEW_SHA256="ed459b696ed0f854e19facbd7f231b2282f1d707fe0c48d153e8ba4e872c846b"
VIEW_URL="https://storage.googleapis.com/chrome-for-testing-public/$VIEW_BUILD/linux-arm64/chrome-headless-shell-linux-arm64.zip"
VIEW_DIR="$R/opt/atlas/browser"

VIEW_PKGS=(
    libglib2.0-0t64 libnspr4 libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libatspi2.0-0t64 libdbus-1-3
    libx11-6 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxrandr2 libxcb1
    libxkbcommon0 libgbm1 libexpat1 libudev1 libasound2t64 fonts-liberation unzip
)
MISSING_PKGS=()
for p in "${VIEW_PKGS[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || MISSING_PKGS+=("$p")
done
# Atlas works without it, so a failed download is a warning. A wrong file is not.
VIEW_OK=1
if [[ ${#MISSING_PKGS[@]} -gt 0 ]]; then
    info "Installing the browser's libraries ..."
    export DEBIAN_FRONTEND=noninteractive
    { retry 3 15 apt-get update -qq && retry 3 15 apt-get install -y -qq --no-install-recommends "${MISSING_PKGS[@]}" >/dev/null; } || VIEW_OK=""
fi

if [[ -x "$VIEW_DIR/$VIEW_BUILD/chrome-headless-shell" ]]; then
    log "Browser $VIEW_BUILD already installed"
elif [[ -n "$VIEW_OK" ]]; then
    info "Downloading the browser (about 130 MB) ..."
    VIEW_TMP="$(mktemp -d)"
    if retry 3 15 wget -q -O "$VIEW_TMP/browser.zip" "$VIEW_URL"; then
        echo "$VIEW_SHA256  $VIEW_TMP/browser.zip" | sha256sum -c --status \
            || die "The downloaded browser is not the expected file. Nothing was installed."
        unzip -q "$VIEW_TMP/browser.zip" -d "$VIEW_TMP"
        mkdir -p "$VIEW_DIR"
        rm -rf "${VIEW_DIR:?}/$VIEW_BUILD"
        chmod -R a+rX,go-w "$VIEW_TMP/chrome-headless-shell-linux-arm64"
        mv "$VIEW_TMP/chrome-headless-shell-linux-arm64" "$VIEW_DIR/$VIEW_BUILD"
        log "Browser $VIEW_BUILD installed"
    else
        VIEW_OK=""
    fi
    rm -rf "$VIEW_TMP"
fi
if [[ -x "$VIEW_DIR/$VIEW_BUILD/chrome-headless-shell" ]]; then
    ln -sfn "$VIEW_BUILD/chrome-headless-shell" "$VIEW_DIR/chrome-headless-shell"
fi
[[ -n "$VIEW_OK" ]] || warn "The browser could not be installed: a NOMAD handheld can't show Atlas's page yet. Re-run with --only 35 and Internet."
