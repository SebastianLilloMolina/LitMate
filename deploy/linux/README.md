# Despliegue de LitMate con Gunicorn, Redis, Nginx y Cloudflare

La instalación actual de Windows y esta configuración tienen arranques separados. En el despliegue nuevo, Cloudflare Tunnel entrega HTTPS al navegador y envía las solicitudes a Nginx por la red privada de Compose. Nginx entrega el tráfico a Gunicorn en `127.0.0.1:8010`, dentro del espacio de red compartido. Gunicorn ejecuta Django con su control de acceso HTTPS y Basic, si está habilitado. El perfil de servidor usa un proceso Gunicorn con ocho hilos para conservar el límite de consultas simultáneas de IA definido por el proyecto.

Redis proporciona la caché de Django, las pausas de proveedores, los límites temporales y los bloqueos de IA. Una red interna lo conecta con la aplicación. Reiniciar Redis reinicia esos datos temporales. Las cuentas y el catálogo siguen en sus bases MySQL, y los avatares e índices locales conservan sus archivos persistentes.

## Qué instalar

- En Windows, abre Docker Desktop con el motor de contenedores Linux. Si cambia el equipo, instala [Docker Desktop con WSL 2](https://docs.docker.com/desktop/setup/install/windows-install/). Gunicorn, Redis, Nginx y el conector `cloudflared` se descargan como parte de Compose.
- En un servidor Linux, instala [Docker Engine](https://docs.docker.com/engine/install/) y [Docker Compose](https://docs.docker.com/compose/install/linux/). Mantén un servidor MySQL accesible por red privada, Ollama con el modelo indicado y SearXNG si usarás búsquedas externas.
- Cloudflare se administra desde su panel. El conector se inicia al sumar el archivo `compose.tunnel.yaml`. Configura la cuenta, el dominio y el túnel antes de hacerlo.

En cualquier equipo verifica `docker info --format "{{.OSType}}"`. Debe devolver `linux`. Usa Compose 2.30 o posterior para leer el archivo privado de variables en formato literal.

## Configuración para un servidor con los datos de LitMate

1. Desde la raíz del repositorio, copia `deploy/linux/.env.compose.example` a `deploy/linux/.env.compose.local` y `deploy/linux/.env.deploy.example` a `deploy/linux/.env.deploy.local`. Completa este último con valores literales sin comillas envolventes. Crea la carpeta de datos privada de la primera configuración. Usa una ruta con permisos de lectura y escritura para el usuario contenedor UID 10001. Restringe los archivos de configuración y el token al operador y a Docker.
2. Prepara las bases MySQL desde respaldos consistentes y verifica la restauración antes de una mudanza de servidor. Usa dos bases y dos usuarios distintos. El usuario del catálogo requiere permisos de solo lectura. El de cuentas requiere lectura y escritura sobre su propia base. Restaura el esquema MySQL de cuentas ya preparado, que conserva las referencias al catálogo mediante identificadores. Configura los hosts, puertos, contraseñas y CA. El perfil verifica el certificado y el nombre del servidor MySQL. Conserva los nombres de bases ya verificados en el proyecto.
3. Copia los avatares de `data/accounts/avatars`, los archivos de medios autorizados del runtime y los índices RAG que usa el sistema al directorio privado, conservando sus rutas relativas bajo `/app/data`. SQLite en `LITMATE_ACCOUNTS_DB` identifica la carpeta privada de avatares; la fuente de cuentas en este perfil es MySQL.
4. Usa una clave Django persistente y privada de al menos 32 caracteres y una contraseña Basic de al menos 16 caracteres. Cambiar la clave de firma de Django invalida las sesiones firmadas anteriores. Completa los servicios en `LITMATE_OLLAMA_URL` y `LITMATE_SEARXNG_URL`. En Docker Desktop, `host.docker.internal` permite conectar con servicios locales cuando su configuración de escucha lo admite. En Linux, si los proveedores están en otros contenedores, conecta `app`, Ollama y SearXNG a una red privada dedicada mediante un archivo Compose adicional. Usa los nombres `ollama` y `searxng` en esa red. Comprueba la conectividad desde el contenedor antes del cambio de dominio. Conserva MySQL, Ollama y SearXNG detrás de la red privada.
5. Valida la configuración y construye la imagen. `config --quiet` comprueba el archivo sin mostrar las variables privadas.

```powershell
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml config --quiet
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml build
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml up -d
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml ps
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml logs --tail 40 app nginx redis
```

Gunicorn comprueba permisos, esquema, modo de solo lectura del catálogo, modelo de Ollama y conexión con Redis al arrancar. Si encuentra migraciones pendientes, prepara y comprueba la base en una copia separada antes de aplicar cambios a producción. El procedimiento anterior de creación de una base nueva está en `scripts/accounts/prepare_mysql.py` y utiliza credenciales protegidas de Windows.

Para un chequeo local temporal, añade `-f compose.local.yaml` antes de `up -d`. El puerto sólo escucha en `127.0.0.1:18010`. Cambia el encabezado Host al del origen configurado. Con Basic, curl solicitará la contraseña.

```powershell
curl.exe -fsS -u demo -H "Host: litmate.example.test" http://127.0.0.1:18010/_health/live/
```

El perfil HTTPS usa cookies seguras. Comprueba autenticación y sesión en el navegador mediante el HTTPS del túnel. Quita el acceso temporal antes de publicar con `down` y un nuevo `up` usando sólo el archivo de despliegue y el del túnel.

## Cuando tengas el dominio .cl

1. Registra el nombre disponible en NIC Chile. En Cloudflare, agrega el dominio y obtén sus dos servidores de nombre. Configúralos en NIC Chile y espera que Cloudflare confirme la zona como activa. [NIC Chile](https://www.nic.cl/) · [Activación de una zona de Cloudflare](https://developers.cloudflare.com/dns/zone-setups/full-setup/setup/)
2. Crea un túnel administrado desde Cloudflare. Agrega un hostname público para el dominio elegido, con servicio `http://app:8081`. Conserva el encabezado Host de ese nombre. Usa ese mismo origen en `LITMATE_PUBLIC_ORIGIN`, por ejemplo `https://litmate.cl`. Guarda el token de ese túnel, como única línea del archivo privado indicado en `LITMATE_TUNNEL_TOKEN_FILE`. En Linux, concede lectura al UID 65532 del conector. [Configurar Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/)
3. Habilita la redirección de visitantes HTTP a HTTPS y mantén el caché de Cloudflare en bypass para el hostname de LitMate. Esto protege páginas con sesión y evita cachear los eventos SSE. [Reglas de caché de Cloudflare](https://developers.cloudflare.com/cache/how-to/cache-rules/settings/)
4. Levanta el conjunto con el conector y verifica el estado del túnel en el panel de Cloudflare.

```powershell
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml -f compose.tunnel.yaml config --quiet
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml -f compose.tunnel.yaml up -d
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml -f compose.tunnel.yaml ps
```

5. Verifica en el dominio HTTPS la puerta Basic, `/_health/ready/`, el inicio de sesión, una respuesta del chat con eventos SSE, el historial, las reseñas y el retorno de Webpay en integración. Para la vuelta a la versión anterior, retira el hostname del túnel y recupera el arranque anterior de Waitress y Funnel. Si cambiaste de servidor MySQL, coordina la ventana de cambio y conserva las escrituras posteriores al corte antes de volver a una base anterior.

## Detener

```powershell
docker compose --env-file deploy/linux/.env.compose.local -p litmate-deploy -f compose.deploy.yaml -f compose.tunnel.yaml down
```

Usa los mismos archivos Compose del arranque. El directorio montado y las bases MySQL permanecen fuera del ciclo del contenedor.
