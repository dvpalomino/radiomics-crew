# Revisión sistemática y metaanálisis (`meta`)

## Quién hace qué

Los agentes leen y juzgan. Buscar, contar, comprobar citas y calcular lo hace Python, de modo que repetir un cálculo da siempre el mismo resultado.

| Etapa | Comando | Agentes | Programa |
|---|---|---|---|
| Protocolo | `init`, `lock`, `amend` | Redactan un borrador | Valida, calcula la huella y registra enmiendas |
| Búsqueda | `search`, `import`, `snowball` | Ninguno | Traduce los conceptos a cada base, descarga, deduplica y mide cuántos estudios conocidos aparecen |
| Cribado | `screen`, `fulltext` | Dos revisores y un árbitro | Calcula kappa y obtiene los textos |
| Extracción | `extract` | Dos extractores y un árbitro | Busca cada cita en el artículo y cada número en la cita |
| Riesgo de sesgo | `extract` | Dos evaluadores y un árbitro | Deriva el juicio de las respuestas con una regla fija |
| Síntesis | `synthesize` | Ninguno | Todo |
| Conclusiones | `conclude` | Redactor y crítico | Elimina frases con números o estudios que no están en los resultados |
| Informe | `report` | Ninguno | Todo |

`run` ejecuta las etapas en orden y salta lo que ya está hecho. `status` dice qué queda y cuántas llamadas al modelo costará.

## El protocolo

Nada sobre una pregunta concreta está en el código. Criterios, conceptos de búsqueda, desenlaces, medidas, moderadores y plan de síntesis salen de `protocol.yaml`. Se fija con `lock` antes de buscar. Si después cambia, el programa se detiene hasta que lo registres con `amend --reason`, y el informe indica en qué etapa ocurrió.

Tipos de revisión: `reliability`, `accuracy`, `prediction`, `comparison`, `association` y `prevalence`. El tipo elige el instrumento de riesgo de sesgo; puedes indicar otro en `risk_of_bias`.

Medidas:

| Medida | Escala de análisis | Varianza a partir de |
|---|---|---|
| `icc`, `ccc`, `correlation` | z de Fisher | IC, error estándar o tamaño muestral |
| `proportion` | logit | Numerador y denominador, o IC |
| `auc` | logit | IC, error estándar o tamaño de cada clase (Hanley-McNeil) |
| `auc_difference` | natural | IC de la diferencia, o cada AUC con correlación supuesta |
| `ratio`, `ratio_of_means` | logaritmo | IC, o medias, DE y n |
| `mean`, `mean_difference`, `smd` | natural | DE y n, o IC |
| `sens_spec` | bivariante | Tabla 2x2 |

Si un artículo no da lo necesario, el efecto no se agrupa y el informe dice por qué. Ninguna varianza se imputa en silencio.

**Las características no son independientes.** Que el 83% de 1.000 características sea robusto no equivale a 1.000 ensayos independientes. Con `unit_of_analysis: features` la varianza se multiplica por un efecto de diseño de 10. Ese 10 es un supuesto, no un valor estimado: ajústalo en `design_effect`. El informe repite el análisis con 1 y con el triple.

## Bases de datos

PubMed, Europe PMC (incluye medRxiv y bioRxiv), OpenAlex, Semantic Scholar y arXiv. OpenAlex exige una clave gratuita, también para seguir citas. Para Embase, Scopus, Web of Science o IEEE Xplore, exporta en RIS, NBIB, BibTeX o CSV:

```bash
python -m radiomics_crew meta import reviews/combat embase.ris --label Embase
```

Si una base falla, o si hay más resultados que `max_per_database`, el informe lo señala como pendiente.

Los textos que no estén en abierto aparecen en `fulltext/missing.csv`. Guarda el PDF en `fulltext/pdf/` con el nombre indicado y repite `fulltext`.

## Estadística

- Un efecto por estudio: efectos aleatorios por REML con intervalo de Hartung-Knapp-Sidik-Jonkman. Con dos estudios, o si tau² es 0, intervalo de Wald, como recomienda Cochrane.
- Varios efectos por estudio: modelo de efectos correlacionados y jerárquicos con varianza robusta CR2 y grados de libertad de Satterthwaite (Pustejovsky y Tipton, 2022). Dentro de cada estudio se usa la varianza media, porque con varianzas desiguales un efecto podría recibir peso negativo.
- Sensibilidad y especificidad: modelo bivariante de Reitsma. Se usa una tabla por estudio, con preferencia por la validación externa.
- Intervalo de predicción, tau² con intervalo Q-profile, I², subgrupos y metarregresión con ajuste de Holm.
- Sensibilidad: sin estudios de alto riesgo, sin preprints, tratando como uno los estudios que comparten un dataset público, y variando los supuestos de correlación.
- Efectos de estudios pequeños con 1/√n como predictor, porque el error estándar de un AUC o un logit depende de su propio valor.
- Si no hay estudios suficientes, mediana, rango y prueba de los signos sobre la dirección del efecto.

Los resultados coinciden con `metafor` (R). Los intervalos CR2 no tienen esa comparación externa: se comprueban por su propiedad de insesgadez y por simulación. Cada revisión incluye `results/check_in_R.R` para repetir el análisis sin este paquete.

## Dónde interviene una persona

Los archivos de `human/` son CSV y mandan siempre sobre los agentes. Se abren con Excel, también con separador de punto y coma.

| Archivo | Para qué |
|---|---|
| `screening.csv` | Incluir o excluir un registro (`stage`: `abstract` o `fulltext`) |
| `extraction.csv` | `confirm`, `drop` o `set` un campo de un efecto |
| `risk_of_bias.csv` | Cambiar el juicio de un dominio |
| `certainty.csv` | Valorar la aplicabilidad (`indirectness`) y corregir otros dominios |
| `study_links.csv` | Indicar que dos artículos describen el mismo estudio |
| `validation_sample.csv` | Lo crea `meta sample`: cribas a ciegas y el informe estima la sensibilidad de los agentes |

## Riesgo de sesgo y certeza

Los instrumentos de `knowledge/rob/` son **adaptaciones** de COSMIN, PROBAST+AI, QUADAS-2, QUIPS y JBI con preguntas propias de radiómica marcadas con «R». El de comparación de métodos es propio y no está validado. Para publicar, cítalos como adaptados o sustitúyelos. METRICS usa los ítems, pesos y condiciones originales con el texto abreviado.

La certeza sigue los dominios de GRADE con reglas explícitas, que están en `certainty.py` y se imprimen en el informe. La aplicabilidad no la valora el programa, así que la certeza es provisional hasta que lo haga una persona.
