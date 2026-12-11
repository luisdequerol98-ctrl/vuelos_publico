# Buscador de vuelos baratos

Aplicación local que vigila el precio de un viaje de ida y vuelta, te avisa por
Telegram cuando baja de tu precio objetivo y te propone alternativas más baratas.

## Cómo se usa

1. Doble clic en `arrancar.bat`. Se abre `http://127.0.0.1:5077`.
2. **Ajustes → Telegram**: crea un bot con @BotFather, pega el token, escríbele «hola»,
   pulsa *Detectar mi chat* y *Enviar prueba*.
3. Crea una alerta: origen, destino, primer día de ida, último día de vuelta,
   días en destino (± flexibilidad), precio objetivo, máximo de horas por trayecto
   (opcional) y si solo quieres directos.

**Origen y destino** se buscan escribiendo una ciudad («Lisboa», también en inglés), una isla
o región («Creta», «Canarias»), un país («Japón») o el código («LIS»). La lista tiene los
4.028 aeropuertos con vuelos regulares de OurAirports (`static/aeropuertos.json`); se
regenera con `herramientas/generar_aeropuertos.py`. Si una ciudad tiene varios aeropuertos
(Londres, París, Milán…), hay que elegir uno de la lista.

El **límite de horas** se aplica a la ida y a la vuelta por separado y cuenta las esperas
en las escalas. Si quitarlo sale más barato, la página lo propone como alternativa
(«Aceptar trayectos de hasta 30 h: −51 €»).

**Personas que viajan** (1 a 9 adultos): el objetivo y todos los precios son por persona, y
la página y el aviso de Telegram enseñan también el total del grupo. Google Flights y Wizz
Air buscan con plazas para todos (si la tarifa más barata solo tiene 1 plaza, se ve la
siguiente). Ryanair no admite pasajeros en su consulta de precios por día: da la plaza más
barata, y para un grupo puede salir algo más caro; su enlace ya abre la reserva para todos.
Se cambia en cada alerta con el botón «Personas».

Las revisiones se hacen solas **5 veces al día a horas aleatorias** (se sortean cada
medianoche, separadas al menos 2 h). Solo se hacen si el ordenador está encendido y
la aplicación abierta. Si a una hora sorteada el equipo estaba apagado o suspendido
más de 45 minutos, esa revisión se marca como perdida.

## Revisar con el PC apagado (GitHub Actions)

En **Ajustes → Revisar con el PC apagado** se conecta con un repositorio de GitHub
(privado o público, ver más abajo). A partir de ahí:

- GitHub Actions revisa los precios aunque el PC esté apagado (gratis: 2.000 minutos al
  mes en repositorios privados). Google rechaza parte de las consultas (ver «Cuánto se
  consulta»).
- Cada día se eligen al azar 5 de 8 huecos repartidos por el día (el número se cambia en
  Ajustes, máximo 8). GitHub los arranca con horas de retraso (medido en diciembre de 2026:
  entre 8 y 17 h), así que la página enseña las revisiones hechas, no las previstas.
- Tus alertas viven en `alertas.json` (rama principal) y los resultados en `vuelos.db`
  (rama `datos`). Los tokens de Telegram y Aviasales van como **secretos** del repositorio.
- Esta página sigue funcionando igual: enseña lo que ha encontrado GitHub y, al crear o
  cambiar una alerta, la guarda allí (la primera revisión empieza sola en 1-2 minutos).
- Si cambias el código, «Subir el código otra vez» lo actualiza en GitHub.
- «Volver al modo local» hace que vuelva a revisar este PC. Para que GitHub deje de
  revisar, desactiva el flujo «Revisar vuelos» en la pestaña *Actions* del repositorio.

Si alguna consulta a Google se pierde, aparece en «Consultas sin respuesta en la última revisión».
Ryanair y Wizz Air funcionan desde GitHub sin problemas.

Token necesario (*fine-grained*, solo para ese repositorio): Actions, Contents, Secrets y
Workflows en *Read and write*.

**Repositorio público** (minutos de GitHub ilimitados y gratis): la app lo acepta si lo
confirmas al conectar. Desde el 20/11/2026 `alertas.json`, la base de datos
(`vuelos.db.cifrado`) y los datos de la página pública van **cifrados** (AES-256-GCM,
`cifrado.py`) con una llave que está en `nube.json` y en el secreto `CLAVE_DATOS`; el
registro de cada ejecución no enseña rutas ni precios. **Guarda `nube.json`**: sin esa llave
no se pueden leer los datos de GitHub (habría que empezar de cero). Los commits que hace la
app usan el correo anónimo de GitHub (`…@users.noreply.github.com`). GitHub desactiva los
flujos programados de un repositorio público tras 60 días sin actividad (avisa por correo y
se reactiva con un clic).

## Compartir: página pública y bot de Telegram

Cualquiera con el enlace de la **página pública** (GitHub Pages, carpeta `docs`, se sube con
«Subir el código otra vez») puede crear alertas sin cuenta ni instalar nada:

1. Rellena el mismo formulario y pulsa «Crear alerta en Telegram». La página no guarda nada:
   abre tu bot con la alerta dentro del enlace (`t.me/<bot>?start=BCN_LIS_…`).
2. El bot (`bot.py`, flujo `bot.yml`) da de alta la alerta con el chat de esa persona y le
   contesta con su **enlace personal**. Mira los mensajes en cada arranque de «Revisar vuelos»
   y al terminar cada revisión, unas 10-15 veces al día: puede tardar unas horas. (Pide además
   un arranque cada 10 minutos, pero GitHub solo concede 2 o 3 al día.)
3. Los avisos le llegan a su Telegram. Con el enlace personal ve sus alertas, gráficos e
   historial: tras cada revisión GitHub deja un archivo cifrado por persona en `web/` (rama
   `datos`) y su navegador lo descifra con la llave del enlace (va detrás de `#`, nunca se
   envía a ningún servidor, y la página la quita de la barra de direcciones).
4. En el bot: `/alertas` lista las suyas, con `/pausar_N`, `/reanudar_N` y `/borrar_N`.

Límites: 3 alertas activas por persona y 15 en total (cada alerta alarga cada revisión 2-10
minutos). Tus alertas (las de esta página o las que crees desde el bot) no tienen límite.
En esta página las alertas de otras personas aparecen con «de Ana» y las puedes gestionar.
En Ajustes → Compartir están la página pública y tu enlace personal.

Hay que activar GitHub Pages una vez: *Settings → Pages* del repositorio → *Deploy from a
branch* → rama `main`, carpeta `/docs` → *Save*.

**Redes de empresa**: si la red inspecciona HTTPS (Netskope, Zscaler…), la app usa los
certificados de Windows gracias a `truststore`; sin eso, GitHub falla con
`CERTIFICATE_VERIFY_FAILED`.

## Qué consulta

| Fuente | Qué aporta | Coste |
|---|---|---|
| Google Flights | Casi todas las aerolíneas y agencias, solo ida por día + ida y vuelta en las 12 mejores combinaciones | Gratis, sin clave |
| Ryanair | Precio más barato de cada día (Google Flights también la muestra ya en algunas rutas, pero esta consulta no falla) | Gratis, sin clave |
| Wizz Air | Precio más barato de cada día (igual que Ryanair). Cobra en la moneda del aeropuerto de salida: se pasa a euros con el cambio del BCE del día | Gratis, sin clave |
| SerpApi (opcional) | Los precios de Google Flights cuando Google no contesta | 250 búsquedas gratis al mes |
| Aviasales (opcional) | Precios vistos por otros usuarios en las últimas 48 h | Token gratuito de travelpayouts.com |

Duraciones: Google Flights y Ryanair dan horas reales (con zonas horarias). Wizz Air no
da hora de llegada, así que su duración se estima por distancia (se marca con «≈»).

## Cuánto se consulta

Cuantas más consultas se hacen, más rechaza Google: a veces enseña una página para comprobar
que no eres un robot («Could not find flight data») y a veces devuelve un error («Extra
data»). Para no saturarlo:

- **Dos revisiones completas cada 24 h** (separadas al menos 8 h): todas las fechas.
- **El resto, rápidas**: las 8 fechas más baratas de ida y de vuelta, hasta 8 sin precio
  reciente y las 8 mejores combinaciones de ida y vuelta. Los demás precios de Google se
  heredan de la revisión anterior si tienen menos de 24 h (la página dice cuándo se vieron).
- «Revisar ahora» hace siempre una completa.
- Si Google rechaza 8 seguidas, espera 3-5 minutos y sigue; si vuelve a pasar, lo deja para la
  próxima revisión.
- Solo se avisa por Telegram de precios vistos en esa misma revisión, nunca de los heredados.

**SerpApi, la reserva** (opcional; clave en Ajustes, 250 búsquedas gratis al mes): solo se usa si
Google corta la revisión o deja más del 10 % de las fechas sin precio, como mucho una vez cada
20 h por alerta. Una búsqueda da el precio de todos los días de salida para tu duración exacta
(para 1 persona, sin límite de horas: son precios orientativos). Si el más barato baja de tu
objetivo, se comprueba con todas las personas antes de avisarte; con límite de horas se
comprueba siempre. En total, de 1 a 3 búsquedas cada vez.

En cada revisión completa se mira tu rango **± 5 días** y tu duración **± 2 días**, para poder
proponer alternativas. Cada combinación se queda con lo más barato entre dos billetes
de solo ida (pueden ser de webs distintas) y un billete de ida y vuelta.

## Qué enseña la página

- Mejor precio en tus fechas frente a tu objetivo, mejor precio hasta ahora y número de revisiones.
- **Historial de precios**: el mejor precio hasta ahora (qué vuelo era, cuándo salió y cuánto
  cuesta hoy esa misma combinación), el gráfico por revisión con el mínimo marcado, en total y
  por web, y la tabla de todas las revisiones con el cambio frente a la anterior.
- **Calendario de precios**: día de salida × días en destino.
- **Cómo pagar menos**: otra duración, salir antes o volver después, aceptar escalas,
  el día de la semana más barato y, cuando hay datos, la franja horaria de búsqueda más barata.
- **¿Influye la hora de búsqueda?**: cada vuelo se compara con su propio precio medio
  de ese día, por franjas (madrugada, mañana, tarde, noche). Necesita unos días de datos.
- Las 10 combinaciones más baratas y el registro de avisos enviados.

## Avisos

Se envía un aviso cuando el mejor precio en tus fechas es igual o inferior a tu
objetivo. No se repite mientras no baje más; si vuelve a subir por encima, el siguiente
cruce vuelve a avisar (salvo que la revisión haya quedado incompleta: entonces no se sabe si
ha subido).

## Archivos

- `app.py`: servidor web y API · `motor.py`: revisiones, combinaciones, alternativas y análisis horario
- `fuentes.py`: Google Flights, Ryanair y Aviasales · `planificador.py`: las 5 horas aleatorias
- `avisos.py`: Telegram · `db.py`: base de datos `vuelos.db` · `static/`: la página (también la pública)
- `bot.py`: el bot de Telegram · `cifrado.py`: cifrado de lo que va a GitHub · `reglas.py`: validación
  de alertas y código del enlace del bot · `informe.py`: lo que enseña la página de cada alerta
- `static/aeropuertos.json` y `herramientas/generar_aeropuertos.py`: el buscador de aeropuertos
- `buscador.log`: registro de cada revisión y de los errores

## Límites conocidos

- Precios por persona adulta, en euros, clase turista.
- Google Flights, Ryanair y Wizz Air no tienen API oficial: si cambian su web, la fuente
  puede dejar de responder. La página lo muestra en «Consultas sin respuesta».
- Equipaje facturado y tasas de pago con tarjeta no incluidos (sobre todo en low cost).
