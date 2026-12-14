name: 02 Wallet Monitor 3h Summary

on:
  schedule:
    # Co 3 godziny: 9:10, 12:10, 15:10, 18:10, 21:10, 0:10, 3:10, 6:10 (czas PL, zima = UTC+1)
    - cron: '10 2-23/3 * * *'
  workflow_dispatch:
    inputs:
      dry_run:
        description: 'Rebalancing próbny: pokaż plan zleceń, ale nic nie wysyłaj na giełdę'
        type: boolean
        default: true

permissions:
  contents: write

concurrency:
  group: wallet-monitor-3h-summary
  cancel-in-progress: false

jobs:
  summary:
    runs-on: ubuntu-latest
    timeout-minutes: 45            # raport + do 25 min oczekiwania na Twoją akceptację
    steps:
      - uses: actions/checkout@v5

      - uses: actions/setup-python@v6
        with:
          python-version: '3.11'

      - run: pip install requests hyperliquid-python-sdk==0.24.1

      - name: Run 02_Wallet_Monitor_3h_summary
        env:
          TELEGRAM_TOKEN: ${{ vars.TELEGRAM_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ vars.TELEGRAM_CHAT_ID }}
          TELEGRAM_THREAD_BEST_SUMMARY: ${{ vars.TELEGRAM_THREAD_BEST_SUMMARY }}
          WHALE_ADDRESS: ${{ vars.WHALE_ADDRESS }}
          MY_ADDRESS: ${{ vars.MY_ADDRESS }}
        run: python 02_Wallet_Monitor_3h_summary.py

      - name: Save 02_wallet_monitor_3h_summary.json
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"
          git add 02_wallet_monitor_3h_summary.json
          if ! git diff --staged --quiet; then
            git commit -m "chore: update 02_wallet_monitor_3h_summary.json [skip ci]"
            for i in 1 2 3 4 5; do
              git pull --rebase origin "${{ github.ref_name }}" && git push && exit 0
              sleep $((i * 3))
            done
            exit 1
          fi

      # Uruchamia się tylko wtedy, gdy raport wygenerował akcje do wykonania (plik rebalance_plan.json).
      - name: Run 03_Rebalance (plan do akceptacji w Telegramie)
        if: ${{ hashFiles('rebalance_plan.json') != '' }}
        env:
          TELEGRAM_TOKEN: ${{ vars.TELEGRAM_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ vars.TELEGRAM_CHAT_ID }}
          TELEGRAM_THREAD_BEST_SUMMARY: ${{ vars.TELEGRAM_THREAD_BEST_SUMMARY }}
          TELEGRAM_CHAT_ID_PRIVATE: ${{ vars.TELEGRAM_CHAT_ID_PRIVATE }}
          MY_ADDRESS: ${{ vars.MY_ADDRESS }}
          HL_AGENT_KEY: ${{ secrets.HL_AGENT_KEY }}
          DRY_RUN: ${{ inputs.dry_run }}
        run: python 03_Rebalance.py
