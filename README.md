# bitDrop Web

Escaparate público de bitDrop | Chollos Tech: https://tarasnk3.github.io/bitdrop-web/

- Canal de Telegram: https://t.me/bitdrop_es
- Bluesky: https://bsky.app/profile/bitdrop.bsky.social

La web se publica con GitHub Pages desde la rama `main`. Las ofertas se leen de `ofertas.json`.
Algunos enlaces son de afiliado.

## Comparador y páginas por producto

`motor.py` se ejecuta cada hora en una Raspberry Pi: guarda en SQLite los
precios que ve (ofertas del bot y feed público de Chollometro) y genera:

- `comparador.json`: historial por producto (precio actual, mínimo, media,
  máximo, veredicto y `slug`), que alimenta `comparador.html`.
- `producto/<slug>.html`: una página fija por producto, con precio de hoy,
  mínimo histórico, gráfica, veredicto y datos estructurados, para que quien
  busque ese producto en Google aterrice en bitDrop.
- `sitemap.xml`: portada, comparador, guías, alertas y todas las
  páginas de producto.
- `feed.xml`: RSS con los 30 productos más recientes (precio, mínimo,
  veredicto y enlace a su página), enlazado desde portada y comparador.
- `alertas.html` («Sigue los precios»): página fija que explica cómo seguir bajadas sin
  cuentas ni correo (Telegram, RSS, favoritos). Aún no hay alertas
  personalizadas por producto; la página lo dice claramente.

La publicación sube solo los archivos cambiados (comparando el SHA de blob
git de cada archivo con el árbol remoto) en un único commit mediante la
Git Data API de GitHub; si nada cambió, no se crea ningún commit. Las
páginas de productos que ya no existen se borran en el mismo commit. La
clave de publicación es un token fine-grained limitado a este repositorio
que vive solo en la Pi (`~/.config/bitdrop-motor/token`), nunca en el código.

## Guías e imagen social

- `og-image.png` (1200×630): imagen social enlazada con `og:image` y
  `twitter:image` en portada, comparador, guías y páginas de producto.
- `guia/`: guías evergreen (auriculares, juegos PS5, periféricos
  gaming) que el motor regenera en cada ejecución desde los datos
  actuales y publica en el mismo commit si cambian. Si una categoría
  baja de 5 productos, se conserva la guía publicada. El motor agrupa
  por ASIN/ID de tienda cuando la URL lo trae, descarta titulares
  basura del feed (precio en el título, regiones extranjeras, reclamos)
  y no da puntuación hasta tener 3 muestras («sin datos aún»).
