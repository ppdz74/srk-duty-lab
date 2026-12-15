#!/bin/bash
# Установка агентов дежурного СРК на rocky1. Запуск от vagrant, БЕЗ sudo: bash /vagrant/srk/agents/install.sh
# Сначала должен быть выполнен server/install.sh на rocky2.
set -e
echo "[1/4] Файлы агентов -> ~/srk-agents"
mkdir -p ~/srk-agents
cp /vagrant/srk/agents/*.py ~/srk-agents/

echo "[2/4] Алиас rocky2 в ~/.ssh/config (короткие команды «куда пройти»)"
if ! grep -q '^Host rocky2' ~/.ssh/config 2>/dev/null; then
  printf 'Host rocky2\n  HostName 192.168.56.12\n  User vagrant\n' >> ~/.ssh/config
fi
chmod 600 ~/.ssh/config
ssh -o BatchMode=yes rocky2 'echo "rocky1 -> rocky2: OK"'

echo "[3/4] Ключ сервера СРК (rocky2) -> authorized_keys rocky1, чтобы rocky2 забирал бэкапы"
KEY=$(ssh -o BatchMode=yes rocky2 'cat ~/.ssh/id_ed25519.pub')
grep -qF "$KEY" ~/.ssh/authorized_keys || echo "$KEY" >> ~/.ssh/authorized_keys
ssh rocky2 "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new vagrant@192.168.56.11 'sudo -n true && echo \"rocky2 -> rocky1 (ssh + sudo): OK\"'"

echo "[4/4] Проверка Python и gigachat"
~/agent/venv/bin/python -c "import gigachat; print('gigachat: OK')"
echo
echo "Готово. Запуск:"
echo "  source ~/.gigachat_env && source ~/agent/venv/bin/activate"
echo "  python ~/srk-agents/srk_duty.py --shift"
