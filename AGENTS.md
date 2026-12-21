# Instrucciones para agentes

## Revisión con centinela

Centinela (la GitHub App `rufus-centinela`) revisa cada PR de este repo: secretos, código inseguro y dependencias
vulnerables, y Claude comenta en las líneas.

- Los cambios van en una rama, con un PR listo para revisar (`gh pr create`). Nada va directo a la rama principal:
  ni un borrador ni un push directo pasan por Claude.
- Tras abrir el PR y tras cada push de correcciones, lanza `gh centinela <número>` (si falta:
  `gh extension install jlopez994/gh-centinela`). Espera a que
  centinela acabe (1-2 min; como mucho 17, y entonces dice «no ha llegado») y saca su revisión.
- Corrige en el PR lo que Claude marque como crítico o alto. Lo demás, a tu criterio.
- No fusiones tú: centinela fusiona el PR (squash) cuando `gh centinela` sale con 0 en el último commit, con la
  revisión entera de Claude de ese commit, y el resto del CI está en verde. Lo medio o bajo que quieras corregir,
  en otro PR. Si dice «no ha llegado», falla o Claude no revisó (o solo en parte), centinela no lo fusiona: avisa
  a quien te lo encargó.
- Si aún faltan commits o no debe fusionarse todavía (orden de despliegue, espera a alguien), ábrelo con
  `gh pr create --draft` y pásalo con `gh pr ready` cuando toque: los borradores ni se revisan ni se fusionan.
