# Instalación y despliegue

La prueba de desarrollo usa los pasos del [README](../README.md). Para una instalación con cuentas, catálogo y recursos persistentes, aprovisiona MySQL 8, un directorio de datos y una CA que el contenedor pueda leer. Concede al usuario del catálogo acceso de lectura y usa otro usuario para el esquema de cuentas. Inicializa el esquema de cuentas desde una base nueva con `python manage.py migrate --database accounts` bajo el perfil de contenedor. Antes de migrar un esquema existente, respáldalo y prueba la restauración en un entorno aislado.

## Configuración

| Archivo o variable | Finalidad |
| --- | --- |
| `.env.example` | Ajustes para la prueba de desarrollo con SQLite local |
| `deploy/linux/.env.deploy.example` | Origen HTTPS, secreto Django, usuarios y rutas de credenciales MySQL, servicios de IA, configuración opcional SMTP y Webpay |
| `deploy/linux/.env.compose.example` | Ubicación del archivo privado de Django y directorio de datos |
| `LITMATE_CONTAINER_CHAT_LLAMA_CPP_URL` | URL privada de llama.cpp compatible con OpenAI, si se utiliza |
| `CACHE_URL` | Redis interno que proporciona el archivo Compose |
| `searxng/compose.env.example` | Secreto propio para el buscador si se ejecuta Compose directamente |

Copia ambos ejemplos de Docker a sus equivalentes `.local`. En el archivo Compose apunta LITMATE_APP_ENV a tu archivo .env.deploy.local y usa un LITMATE_DATA_DIR existente. Sustituye los valores, monta la CA de MySQL en `/app/data/tls/mysql-ca.pem` o configura la ruta correspondiente y mantén el archivo de credenciales fuera de Git. La URL de MySQL debe coincidir con el certificado. Configura `host.docker.internal` si utilizas Docker Desktop o suministra un nombre DNS privado válido para tu instalación. El servicio conversa con Ollama o llama.cpp solo desde una dirección privada admitida por el perfil.

```powershell
Copy-Item deploy/linux/.env.deploy.example deploy/linux/.env.deploy.local
Copy-Item deploy/linux/.env.compose.example deploy/linux/.env.compose.local
docker compose --env-file deploy/linux/.env.compose.local -f compose.deploy.yaml config --quiet
docker compose --env-file deploy/linux/.env.compose.local -f compose.deploy.yaml build app
docker compose --env-file deploy/linux/.env.compose.local -f compose.deploy.yaml run --rm app python manage.py migrate --database accounts
docker compose --env-file deploy/linux/.env.compose.local -f compose.deploy.yaml up -d --wait redis app nginx
```

La aplicación usa loopback compartido con Nginx. Configura Cloudflare Tunnel o un proxy TLS administrado para que el origen privado llegue a Nginx. Define tu dominio en `LITMATE_PUBLIC_ORIGIN`. El proxy de borde comunica con Nginx por la red privada y ninguna ruta de publicación debe enviar tráfico directo a MySQL, Redis, Ollama o SearXNG. Comprueba el dominio con `/_health/ready/` y el chat con una cuenta de prueba.

## Carga bibliográfica e investigador

Aporta tus propios esquemas y fuentes. Consulta los argumentos de los importadores antes de aplicarlos.

```powershell
python manage.py importar_catalogo_gutenberg --help
python manage.py importar_catalogo_mysql --help
python manage.py importar_tramas --help
python manage.py proyectar_catalogo_mysql --help
python manage.py diagnosticar_ia --help
```

El investigador de producción necesita preparar el esquema de conocimiento, una lista de obras autorizadas y credenciales separadas de lectura, control y escritura. Usa `deploy/linux/mysql_research_worker.py` con ese alcance y nunca conectes pruebas de importación a bases reales. Busca la procedencia y la licencia antes de importar contenido. [Atribuciones](ATRIBUCIONES.md)

Habilita SMTP y Webpay solo después de definir los permisos y credenciales de tu instalación. Para reproducir el recorrido de prueba usa Webpay Plus de integración y sus tarjetas oficiales. No introduzcas tarjetas reales en el entorno de integración.

