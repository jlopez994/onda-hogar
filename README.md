# Onda Hogar

[Español](#español) · [English](#english)

## Español

Onda Hogar es el servidor que montas tú, en tu casa o en tu VPS (un mini PC, un NAS, una Raspberry…), para que las
apps de Onda tengan diferido (pausa y retroceso), grabaciones, mando desde el móvil y elegir el origen de cada canal.
Va junto a [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr): Onda Hogar añade la API `/onda/v1/` y un proxy
sirve las dos cosas en un solo puerto.

Es software libre con licencia [AGPL-3.0](LICENSE). **No incluye canales ni listas**: el contenido lo pones tú en tu
Dispatcharr, con fuentes que tengas derecho a usar.

### Montarlo

Hace falta Docker con Compose. Bájate el código, copia la configuración y rellénala:

```bash
git clone https://github.com/jlopez994/onda-hogar.git
cd onda-hogar
cp .env.example .env
```

**Sin Dispatcharr** (lo monta todo: Dispatcharr, Onda Hogar y el proxy):

```bash
docker compose up -d
```

Abre `http://<ip-del-servidor>:9191`, crea el usuario administrador de Dispatcharr, añade tus listas y crea un usuario
para cada persona (con su contraseña XC en «API & XC»). Después edita tu usuario admin, genera su clave de API en la
misma pestaña, ponla en `DISPATCHARR_API_KEY` del `.env` y vuelve a lanzar `docker compose up -d`. Sin esa clave solo
funcionan los canales.

**Si ya tienes Dispatcharr**: pon su dirección en `DISPATCHARR_URL` (por ejemplo `http://192.168.1.10:9191`) y una
clave de API de un admin en `DISPATCHARR_API_KEY`, y lanza solo Onda Hogar y el proxy:

```bash
docker compose -f docker-compose.existing.yml up -d
```

El servidor queda en `http://<ip-del-servidor>:9192` (puerto `ONDA_PORT`).

La imagen de Onda Hogar (`ghcr.io/jlopez994/onda-hogar`, para amd64 y arm64) se descarga sola. Para actualizar:

```bash
docker compose pull && docker compose up -d
```

(con `-f docker-compose.existing.yml` si usas ese). Por defecto va la última 1.x; para fijar una versión, pon
`ONDA_TAG` en `.env`. Si la imagen no se puede descargar, se compila en tu equipo; en ese caso actualiza con
`git pull && docker compose build && docker compose up -d`, porque `pull` no renueva una imagen compilada aquí.

### Acceder desde fuera de casa

Onda no pone ningún relé ni servidor en medio: el acceso desde fuera lo pones tú, de una de estas dos formas.

- **https con tu dominio** (sin nada en los aparatos): apunta un dominio o DDNS a tu IP, redirige el puerto 443 del
  router a este equipo, pon `ONDA_DOMINIO=tu.dominio` en `.env` y arranca con
  `docker compose -f docker-compose.yml -f docker-compose.publico.yml up -d` (o con `docker-compose.existing.yml`).
  Caddy saca el certificado solo y a internet solo salen las rutas de las apps; el panel de Dispatcharr sigue
  solo en casa. En la app, la lista va con `https://tu.dominio`. No sirve si tu operador te pone tras CGNAT.
- **VPN**: la de tu router (WireGuard) o [Tailscale](https://tailscale.com) en el servidor y en tus aparatos.

No abras a internet el puerto de casa (`ONDA_PORT`): va sin https y deja ver todo Dispatcharr. Si pones otro proxy
o túnel delante de Caddy, o usas Docker Desktop, lee «La IP del cliente» en `docs/api.md`: sin `trusted_proxies`, todo
internet parecería venir de casa.

### Conectarlo con la app

En el panel de Onda (o en «Mi lista» de la app) añade una lista Xtream con la URL de tu servidor (la del proxy, por
ejemplo `http://192.168.1.10:9191`) y tu usuario y contraseña XC de Dispatcharr. Los canales funcionan con cualquier
cuenta; con Onda Plus la app detecta el servidor y activa los extras.

El disco que usan el diferido y la caché de grabaciones, y si lo grabado se borra solo, se ajustan en `.env` (ver
`.env.example`). La API que usan las apps está en [docs/api.md](docs/api.md).

### Organizador

Onda Hogar mira cómo va cada origen al verlo (cortes, saltos de origen, si va por debajo de tiempo real) y cada noche
ordena los orígenes de cada canal: tu favorito primero, luego los más fiables y luego los de mejor calidad. Tras un
fallo, el origen que funciona pasa a ser el primero. Solo mueve por lo medido: sin medidas, ni las de Onda Hogar ni la
resolución y fps que mide Dispatcharr, el orden se queda como está. Con `config/organizador.toml` (ver
[el ejemplo](config/organizador.example.toml)) también junta en un canal el mismo canal de varios proveedores y puede
crear los que faltan; nunca toca el nombre, el número ni el grupo de tus canales ni borra los que creaste tú.
`ORGANIZADOR=0` en `.env` lo apaga del todo.

### Por qué se cortó

Cuando un canal se corta o se congela, la app se lo cuenta a tu servidor (y a nadie más), que apunta en su log el canal,
el aparato, el origen, cuánto duró y el culpable más probable: el proveedor, la red, Dispatcharr o la app.

```bash
docker compose logs --since 24h onda-home | grep 'corte culpable='
```

Qué significa cada campo, en [docs/api.md](docs/api.md#la-caja-negra-por-qué-se-cortó-un-canal).

### Tu servidor desde la app

En el móvil o la tableta, Ajustes → «Tu servidor» enseña cómo fue la última pasada, ordena ahora, apaga la de cada
noche, reagrupa los canales con vista previa y edita la configuración del organizador (lo guardado ahí manda sobre
`config/organizador.toml`). Solo entra quien tenga en la app la lista de un usuario **administrador de Dispatcharr**:
quién administra se decide en Dispatcharr, como el resto de usuarios. Lo que cambies vale para todos los usuarios del
servidor, porque los canales de Dispatcharr son comunes. Pon usuarios normales en las teles de los demás.

Solo funciona por https o desde casa o tu VPN. Detalle en [docs/api.md](docs/api.md#administración-desde-la-app).

## English

Onda Hogar is the server you run yourself, at home or on your own VPS (a mini PC, a NAS, a Raspberry Pi…), so the Onda
apps get timeshift (pause and rewind), recordings, the phone remote and per-channel source selection. It sits next to
[Dispatcharr](https://github.com/Dispatcharr/Dispatcharr): Onda Hogar adds the `/onda/v1/` API and a proxy serves both on
a single port.

It is free software under the [AGPL-3.0](LICENSE). **It includes no channels or playlists**: you add the content to your
own Dispatcharr, from sources you are entitled to use.

### Install

You need Docker with Compose. Get the code, copy the settings and fill them in:

```bash
git clone https://github.com/jlopez994/onda-hogar.git
cd onda-hogar
cp .env.example .env
```

**Without Dispatcharr** (runs everything: Dispatcharr, Onda Hogar and the proxy):

```bash
docker compose up -d
```

Open `http://<server-ip>:9191`, create the Dispatcharr admin user, add your playlists and create a user for each person
(with an XC password under "API & XC"). Then edit your admin user, generate its API key on that same tab, put it in
`DISPATCHARR_API_KEY` in `.env` and run `docker compose up -d` again. Without that key only the channels work.

**If you already run Dispatcharr**: set its address in `DISPATCHARR_URL` (for example `http://192.168.1.10:9191`) and
an admin API key in `DISPATCHARR_API_KEY`, then start only Onda Hogar and the proxy:

```bash
docker compose -f docker-compose.existing.yml up -d
```

The server is then at `http://<server-ip>:9192` (`ONDA_PORT`).

The Onda Home image (`ghcr.io/jlopez994/onda-hogar`, for amd64 and arm64) is downloaded automatically. To update:

```bash
docker compose pull && docker compose up -d
```

(with `-f docker-compose.existing.yml` if you use that one). It runs the latest 1.x by default; to pin a version, set
`ONDA_TAG` in `.env`. If the image can't be downloaded, it's built on your machine; in that case update with
`git pull && docker compose build && docker compose up -d`, because `pull` doesn't refresh an image built locally.

### Access from outside your home

Onda runs no relay or server in between: remote access is up to you, in one of two ways.

- **https with your domain** (nothing to set up on the devices): point a domain or DDNS name at your IP, forward
  port 443 on your router to this machine, set `ONDA_DOMINIO=your.domain` in `.env` and start with
  `docker compose -f docker-compose.yml -f docker-compose.publico.yml up -d` (or with `docker-compose.existing.yml`).
  Caddy gets the certificate on its own and only the app routes reach the internet; the Dispatcharr dashboard stays
  home-only. In the app, use `https://your.domain` for the list. It doesn't work if your ISP puts you behind CGNAT.
- **VPN**: your router's (WireGuard) or [Tailscale](https://tailscale.com) on the server and your devices.

Do not expose the home port (`ONDA_PORT`) to the internet: it has no https and shows all of Dispatcharr. If you put
another proxy or tunnel in front of Caddy, or use Docker Desktop, read «La IP del cliente» in `docs/api.md`: without
`trusted_proxies`, the whole internet would look like it comes from home.

### Connect it to the app

In the Onda panel (or "My list" in the app) add an Xtream playlist with your server's URL (the proxy's, for example
`http://192.168.1.10:9191`) and your Dispatcharr XC username and password. Channels work with any account; with Onda
Plus the app detects the server and turns on the extras.

Disk limits for timeshift and the recordings cache, and automatic deletion of recordings, are set in `.env` (see
`.env.example`). The API the apps use is documented (in Spanish) in [docs/api.md](docs/api.md).

### Organizer

Onda Home watches how each source behaves while it is played (drops, source switches, falling behind real time) and every
night reorders the sources of each channel: your favorite first, then the most reliable, then the best quality. After a
failure, the source that works moves to the top. It only moves by what has been measured: without Onda Home's data or
the resolution and fps Dispatcharr measured, the order stays as it is. With `config/organizador.toml`
(see [the example](config/organizador.example.toml)) it also merges the same channel from several providers and can
create the missing ones; it never changes the name, number or group of your channels nor deletes the ones you made.
`ORGANIZADOR=0` in `.env` turns it off completely.

### Why it dropped

When a channel drops or freezes, the app tells your server (and nobody else), which logs the channel, the device, the
source, how long it lasted and the most likely culprit: the provider, the network, Dispatcharr or the app.

```bash
docker compose logs --since 24h onda-home | grep 'corte culpable='
```

Each field is explained (in Spanish) in [docs/api.md](docs/api.md#la-caja-negra-por-qué-se-cortó-un-canal).

### Your server from the app

On a phone or tablet, Settings → "Your server" shows how the last run went, runs it now, turns the nightly run off,
regroups channels with a preview and edits the organizer settings (what you save there overrides
`config/organizador.toml`). Only a playlist with a **Dispatcharr admin** user gets in: who manages the server is decided
in Dispatcharr, like every other user. What you change applies to every user of the server, because Dispatcharr's
channels are shared. Give everyone else's TVs regular users.

It only works over https or from your home network or VPN.
