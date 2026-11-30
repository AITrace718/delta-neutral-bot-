# Bot delta neutral de funding en Hyperliquid

El bot compra una moneda en **spot** y abre un **short del mismo tamaño en perpetuos**. Si el precio sube, gana el spot y pierde el short, y si baja ocurre lo contrario, así que el precio deja de importar. Lo que queda es el **funding**: cuando los longs del perpetuo pagan a los shorts (lo habitual en mercado alcista), el bot cobra cada hora.

```
  long spot  +1 HYPE   ─┐
                         ├─ exposición al precio ≈ 0  →  cobras el funding horario
  short perp −1 HYPE   ─┘
```

## Antes de nada: qué puede salir mal

Una cobertura delta neutral **no está libre de riesgo**. El bot se defiende de cada uno de estos riesgos, pero ninguno desaparece del todo:

| Riesgo | Qué hace el bot |
|---|---|
| El funding se vuelve negativo y pasas a pagar | Sale tras 3 horas seguidas en negativo |
| El precio sube mucho y el short se acerca a la liquidación | Pasa a margen el USDC libre y, si no basta, reduce un 25 % las dos patas |
| Una pata se ejecuta y la otra no | Ejecuta primero el spot y después lo cubre en perps; si la cobertura falla, vende el spot sobrante |
| El token spot se desengancha del perp (UBTC, UETH y USOL son tokens puente de *Unit*) | Sale si se separan más de un 3 % durante dos lecturas seguidas |
| Comisiones de entrada y salida | Solo entra si el funding esperado las recupera en 72 h o menos |
| Fallo del exchange, de la API o de tu ordenador | Guarda el estado en disco; al reiniciar, cubre lo que quedó a medias |
| Pérdida inesperada | Si el capital cae un 5 % desde el máximo, cierra todo y se detiene |

También hay riesgos de los que el bot no puede protegerte: un fallo o hackeo de Hyperliquid o de los puentes, cambios de reglas y errores de código que los tests no hayan cubierto. **Empieza en simulación y después usa poco dinero.** Esto no es asesoramiento financiero.

**Qué rentabilidad esperar:** el funding cambia mucho. Hay semanas que paga un 30–60 % anual y semanas que no paga casi nada. Con apalancamiento 2x, más o menos 2/3 del capital está en spot, así que rindes ~2/3 del APR del funding. El bot solo entra si el funding estimado supera el 15 % anual, así que es normal que pase días sin abrir nada. Si no hay oportunidad, no opera.

---

## 1. Instalación

Necesitas Python 3.10 o superior.

```bash
cd delta-neutral-bot
python -m venv .venv
source .venv/bin/activate          # en Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q                # deben pasar todos los tests
cp config.example.yaml config.yaml
```

## 2. Simulación (modo `paper`, el que viene por defecto)

Usa precios, libros de órdenes y funding **reales** de Hyperliquid, pero con saldos simulados. No necesita claves ni dinero.

```bash
python -m delta_bot scan     # oportunidades de ahora mismo y por qué entraría o no
python -m delta_bot run      # arranca el bot (Ctrl+C para pararlo)
python -m delta_bot serve    # lo mismo, con el panel web (ver sección 5)
python -m delta_bot status   # capital, PnL, funding cobrado, posiciones
```

Déjalo funcionando **al menos 1–2 semanas** y revisa `status` y `equity.paper.csv`. El modo paper simula comisiones, deslizamiento recorriendo el libro real, funding horario sobre el precio oráculo y liquidaciones.

## 3. Testnet (modo `testnet`)

1. Entra en https://app.hyperliquid-testnet.xyz con tu wallet y pide USDC de prueba en el *faucet* (puede pedirte haber depositado antes en mainnet con la misma dirección).
2. Crea una **API wallet** en la página *API* de la app (More → API). Guarda su clave privada. Una API wallet **puede operar pero no puede retirar fondos**.
3. `cp .env.example .env` y rellena `HL_SECRET_KEY` (clave de la API wallet) y `HL_ACCOUNT_ADDRESS` (tu dirección principal).
4. En `config.yaml` pon `mode: testnet` y `python -m delta_bot run`.

En testnet algunas monedas o tokens spot pueden no existir; el bot se lo salta y avisa.

## 4. Dinero real (modo `live`)

- Usa una **wallet dedicada solo al bot**. El bot se niega a arrancar si encuentra posiciones que no abrió y que no están cubiertas.
- La cuenta tiene que estar en **modo estándar** (spot y perps separados), no en *unified account* ni en *portfolio margin*. El bot lo detecta y se para.
- Deposita USDC. El bot reparte solo el dinero entre spot y perps.
- Empieza con poco: `capital_usd: 200`. El bot nunca usa más de `capital_usd`, aunque la cuenta tenga más.
- Arranca con confirmación explícita:

```bash
python -m delta_bot run --confirm-live
```

## 5. Panel en el móvil (PWA)

El bot puede arrancar con un panel web que se instala en el móvil como una app:

```bash
python -m delta_bot serve                  # simulación / testnet
python -m delta_bot serve --confirm-live   # dinero real
```

En la consola aparecen la dirección (`http://localhost:8080`) y un **token** (también se guarda en `panel_token.txt`). En el mismo ordenador basta con abrir esa dirección y pegar el token.

**Qué muestra:**
- **El nivel.** Si la burbuja está entre las dos marcas, el spot y el short se compensan y el precio no te afecta. Si se sale, el bot lo corrige en el siguiente ciclo.
- **Capital.** Muestra lo ganado desde el inicio, el rendimiento anualizado y el funding cobrado. Una barra marca cuánto has caído desde el máximo frente al límite que para el bot.
- **Evolución.** Gráfica del capital en 24 h, 7 días y 30 días. Toca la línea para ver cada valor.
- **Posiciones.** Las dos patas, el funding actual y la distancia a la liquidación (la marca indica dónde empieza a protegerse el bot).
- **Oportunidades y actividad.** Por qué entra o no en cada moneda y todo lo que ha hecho.

**Botones:** *Pausar entradas* y *Reanudar entradas*. *Cerrar todo* cierra cada posición y deja el bot en pausa para que no vuelva a entrar. *Reactivar bot* aparece tras una parada por drawdown o STOP.

### Abrirlo en el móvil

Para que el móvil llegue al bot sin abrir puertos a internet, usa **Tailscale** (gratis para uso personal):

1. Instala Tailscale en el ordenador del bot y en el móvil, con la misma cuenta.
2. En el ordenador del bot, con el panel arrancado:
   ```bash
   sudo tailscale serve --bg 8080
   ```
   Te devuelve una dirección del tipo `https://mi-servidor.tu-red.ts.net`. Si es la primera vez, te pedirá activar HTTPS en tu red de Tailscale con un enlace.

Después tienes dos formas de abrir la app:

**A. Desde GitHub Pages (dirección fija).** La app está publicada en **https://aitrace718.github.io/delta-neutral-bot-/**. Puedes instalarla aunque el bot esté apagado, y con `?demo` al final la ves con datos de ejemplo.
- Arranca el bot autorizando esa web:
  ```bash
  python -m delta_bot serve --allow-origin https://aitrace718.github.io
  ```
  También puedes ponerlo en `config.yaml`: `panel_allowed_origins: ["https://aitrace718.github.io"]`.
- En la app escribe la dirección de Tailscale y el token. Se guardan en el móvil.
- Si el navegador pide permiso para acceder a dispositivos de tu red local, acéptalo: es la app conectando con tu bot.
- Para publicarla tú en tu propio repositorio: Settings → Pages → *Source: GitHub Actions*. Desde ese momento se publica sola cada vez que cambia `delta_bot/web`.

**B. Directamente desde el bot.** Abre en el móvil la dirección de Tailscale y pega el token. No hace falta `--allow-origin`.

**Instalar la app:**
- Android (Chrome): botón *Instalar la app* al final del panel, o menú ⋮ → *Instalar aplicación*.
- iPhone (Safari): botón Compartir → *Añadir a pantalla de inicio*.

Solo los dispositivos de tu cuenta de Tailscale llegan al bot, y además hace falta el token. **No abras el puerto 8080 a internet** ni arranques con `--host 0.0.0.0` en un VPS sin HTTPS: el token viajaría sin cifrar.

**Detalles:**
- La app no tiene que estar abierta para que el bot funcione: el bot corre en el ordenador. Cerrar la app no cambia nada.
- La app no envía avisos con la pantalla apagada. Para eso usa Telegram (ver más abajo).
- Para cambiar el token, borra `panel_token.txt` y reinicia `serve`, o fija uno con la variable `PANEL_TOKEN`. En el móvil, *Desconectar este dispositivo* borra el token guardado.
- Para ver la app con datos de ejemplo, sin bot: añade `?demo` a la dirección.
- `--allow-origin` solo deja que esa web hable con el bot; sigue haciendo falta el token. Cualquier otra web queda bloqueada.

## 6. Controlarlo mientras funciona

| Quieres... | Haz esto |
|---|---|
| Ver cómo va | el panel, o `python -m delta_bot status` |
| Que no abra nada nuevo (pero siga gestionando lo abierto) | *Pausar entradas* en el panel, o crea un archivo vacío llamado `PAUSE` en la carpeta |
| Cerrar todo y que no vuelva a entrar | *Cerrar todo* en el panel |
| Cerrar todo y detener el bot | crea un archivo llamado `STOP` en la carpeta (lo hace en el siguiente ciclo) |
| Cerrar todo ya, con el bot parado | `python -m delta_bot close-all` (`--confirm-live` en real) |
| Reanudar tras un STOP o un drawdown | *Reactivar bot* en el panel, o `python -m delta_bot reset-halt` |

**Ctrl+C** para el bot pero **deja las posiciones abiertas** y cubiertas. Siguen cobrando funding, pero nadie vigila la liquidación. Para un paro largo, usa `close-all`.

**Avisos en el móvil:** rellena `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` en `.env` (crea el bot con @BotFather). Te llegan aperturas, cierres, protecciones de margen y errores.

**24/7:** el bot tiene que estar encendido para vigilar el margen. Lo ideal es un VPS barato con `tmux` o un servicio `systemd`:

```ini
# /etc/systemd/system/delta-bot.service
[Unit]
Description=Delta neutral bot
After=network-online.target

[Service]
WorkingDirectory=/home/TU_USUARIO/delta-neutral-bot
ExecStart=/home/TU_USUARIO/delta-neutral-bot/.venv/bin/python -m delta_bot serve --confirm-live
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

## 7. Cómo decide

**Entra** en una moneda si se cumple todo esto:
- El funding estimado supera `entry_min_apr` (15 %). Se toma lo **peor** entre la tasa actual y la media de 24 h, para no perseguir picos.
- La media de 7 días es positiva y hay al menos 48 h de historial.
- El coste de ida y vuelta (comisiones + deslizamiento medido en el libro real) se recupera en ≤ 72 h.
- Spot y perp cotizan a menos de un 0,5 % el uno del otro, el deslizamiento de cada pata es ≤ 0,2 % y el spot mueve más de 500.000 USD al día.

**Sale** si:
- El funding lleva 3 horas seguidas en negativo (en cualquier momento).
- Spot y perp se separan más de un 3 % (confirmado en dos ciclos).
- Pasadas 24 h, la media de las últimas 6 h cae por debajo del 3 % anual.
- Pasadas 24 h, otra moneda paga al menos 25 puntos más al año (rotación).

**En cada ciclo** (60 s): reconcilia saldos reales, iguala las dos patas si se separan más de un 2 %, vigila la distancia a liquidación y comprueba el drawdown.

Todos los umbrales están en `config.yaml`, comentados.

## 8. Ficheros

```
delta_bot/
  bot.py         bucle principal: entrar, gestionar, proteger, salir
  strategy.py    reglas de entrada y salida, costes
  markets.py     une perp y spot, redondeos de precio y tamaño, libro de órdenes
  executors.py   PaperExecutor (simulación) y LiveExecutor (SDK oficial de Hyperliquid)
  hl_api.py      lecturas de la API pública con reintentos
  state.py       estado en disco (escritura atómica) y registro de capital
  notify.py      log y Telegram
  cli.py         comandos
  server.py      panel web: el bot en un hilo + API JSON con token
  web/           la PWA: index.html, app.js, styles.css, service worker, manifest e iconos
.github/workflows/
  tests.yml      pasa los tests en cada cambio
  pages.yml      publica la PWA en GitHub Pages
tests/           tests: reglas, simulador, fallos de ejecución, reinicios, 30 días de mercado caótico y el panel
```

Cada modo guarda su propio estado (`state.paper.json`, `state.live.json`...), su registro de capital (`equity.<modo>.csv`) y su log (`bot.<modo>.log`), así que la simulación y el dinero real nunca se mezclan.
