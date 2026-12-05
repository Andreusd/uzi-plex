# UziPlex

Serviço em segundo plano que monitora sessões ativas no **Plex Media Server** via WebSocket e Sessions API e gerencia automaticamente a fila de episódios no **qBittorrent** conforme você assiste.

---

## ⚙️ Como Funciona

- **Monitoramento em Tempo Real:** Conecta-se ao Plex via WebSocket e Sessions API.
- **Avanço Inteligente de Fila:** Quando você atinge 90% de um episódio em qualquer dispositivo (Smart TV, celular, PC), altera automaticamente a prioridade dos **próximos 2 episódios** no qBittorrent para download imediato.
- **Notificações:** Dispara notificações no desktop com ícone nativo e suporte opcional ao Telegram.
- **Bandeja do Sistema (Tray):** Inclui indicador nativo na barra de tarefas (StatusNotifierItem/AppIndicator) com status das streams ativas, atalho para abrir o Plex Web no navegador e controles do serviço.

---

## 🚀 Como Executar como Serviço (systemd)

1. **Instalar a unidade do systemd para o usuário:**
   ```bash
   mkdir -p ~/.config/systemd/user
   cp uziplex.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now uziplex.service
   ```

2. **Acompanhar os logs:**
   ```bash
   journalctl --user -u uziplex.service -f
   ```

3. **Verificar status:**
   ```bash
   systemctl --user status uziplex.service
   ```

---

## 🔧 Configuração

As configurações ficam em `~/.config/uziplex/config.json`:

```json
{
  "plex_url": "http://127.0.0.1:32400",
  "plex_token": "SEU_PLEX_TOKEN",
  "qbittorrent_url": "http://localhost:8080",
  "ahead_count": 2,
  "watched_threshold": 0.90,
  "notify_desktop": true,
  "enable_tray": true,
  "telegram_token": "",
  "telegram_chat_id": ""
}
```
