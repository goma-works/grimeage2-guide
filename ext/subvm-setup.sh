#!/usr/bin/env bash
# SubVM (Xubuntu 26.04.1 LTS minimal) 初期セットアップ
# 2026-12-15 作成。VM内で通常ユーザー(sub)として実行する。sudoパスワードは本人が入力。
# やること: アップデート / 基本パッケージ / Guest Additions(apt版) /
#           Google Chrome / Tailscale / Chrome Remote Desktopホスト
# やらないこと: Tailscale・CRDのログイン、キャラのログイン、共有フォルダ/クリップボード有効化
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

echo "== sudo確認（パスワード入力はここで1回） =="
sudo -v

echo "== apt update / upgrade =="
sudo apt-get update
sudo apt-get upgrade -y

echo "== 基本パッケージ =="
# python3: ext-updater用 / dbus-x11・xscreensaver: CRDのXfceセッション用
# virtualbox-guest-*: CD版のビルド(build-essential+headers)を避けるapt版。
#   カーネルモジュールはUbuntuカーネル同梱で、画面リサイズ・時刻同期が目的。
#   共有フォルダ/クリップボードは隔離方針で使わないため版ズレの影響は小さい想定。
sudo apt-get install -y \
  curl ca-certificates gnupg python3 \
  dbus-x11 xscreensaver \
  virtualbox-guest-utils virtualbox-guest-x11

echo "== Google Chrome（公式deb。aptリポジトリはdebが自動登録する） =="
tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT
curl -fsSL -o "$tmpdir/google-chrome.deb" \
  https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt-get install -y "$tmpdir/google-chrome.deb"

echo "== Tailscale（公式aptリポジトリ、26.04=resolute） =="
sudo mkdir -p --mode=0755 /usr/share/keyrings
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/resolute.noarmor.gpg \
  | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/resolute.tailscale-keyring.list \
  | sudo tee /etc/apt/sources.list.d/tailscale.list >/dev/null
sudo apt-get update
sudo apt-get install -y tailscale tailscale-archive-keyring
sudo systemctl enable --now tailscaled

echo "== Chrome Remote Desktopホスト（公式deb） =="
curl -fsSL -o "$tmpdir/chrome-remote-desktop.deb" \
  https://dl.google.com/linux/direct/chrome-remote-desktop_current_amd64.deb
sudo apt-get install -y "$tmpdir/chrome-remote-desktop.deb"
# CRDセッションはXfce固定（コンソール側セッションとは別物。ゲームはコンソール側で動かす）
printf 'exec /etc/X11/Xsession /usr/bin/xfce4-session\n' \
  > "$HOME/.chrome-remote-desktop-session"

echo "== 確認 =="
google-chrome --version || true
tailscale version | head -1 || true
systemctl is-active tailscaled || true
dpkg -l chrome-remote-desktop virtualbox-guest-utils 2>/dev/null | grep '^ii' || true
free -h
df -h /

cat <<'NEXT'

== 次に本人の手が要るもの ==
1. VMを再起動（カーネル/Guest Additions反映）→ 自動ログインでデスクトップ表示を確認
2. sudo tailscale up --hostname=SubVM  → 表示URLでログイン
3. Chromeで remotedesktop.google.com/access → リモートアクセスをON、名前とPIN設定
4. その後スナップショット「素のXubuntu」を取る
NEXT
