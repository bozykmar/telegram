name: 02 Wallet Monitor 3h

on:
  schedule:
    # Uruchomienie co 3 godziny (01:00, 04:00, 07:00, 10:00, 13:00, 16:00, 19:00, 22:00 czasu polskiego CET)
    - cron: '0 */3 * * *'
  workflow_dispatch:

permissions:
  contents: write

concurrency:
  group: wallet-monitor-3h
  cancel-in-progress: false

jobs:
  monitor:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v5

      - name: Set up Python
        uses: actions/setup-python@v6
        with:
          python-version: '3.11'

      - name: Install dependencies
        run: pip install requests

      - name: Run 02_Wallet_Monitor_3h
        env:
          TELEGRAM_TOKEN: ${{ secrets.TELEGRAM_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
        run: python 02_Wallet_Monitor_3h.py

      - name: Save 02_Wallet_History_3h.json
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"
          git add 02_Wallet_History_3h.json
          if ! git diff --staged --quiet; then
            git commit -m "chore: update 02_Wallet_History_3h.json [skip ci]"
            git pull --rebase origin "${{ github.ref_name }}"
            git push
          fi
