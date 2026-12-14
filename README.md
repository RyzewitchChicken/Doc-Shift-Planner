# Planificador de Turnos Médicos

Aplicación web en Flask (español) para planificar y gestionar los turnos mensuales de un departamento médico.

## Funcionalidades principales

- **Tablero publicado**: Vista mensual en cuadrícula por médico con conteo diario, totales de horas y modo de ajustes urgentes con auditoría.
- **Planeamiento (Borrador)**: Generación automática de horarios mensuales (150 h estándar o rango de *Tiempo parcial*), edición rápida por celda con validación en vivo, asignación de turnos a grupos, selección por arrastre de días libres (`DL`), tablas resumen por área (*Alojamiento*, *Intermedios*, *UCI*) y publicación al tablero principal.
- **Gestión de médicos y restricciones**: Reglas combinables por médico (días habilitados de la semana, trabajo en festivos, solo mañanas, cupos mensuales por turno, cupo agrupado de guardias `GD*/GN*`, días específicos por turno).
- **Vacaciones y ausencias**: Registro anticipado de vacaciones (`V`), permisos/licencias (`L`), días no disponibles (`Otro` → `DL`), y rangos de *Tiempo parcial* con bloqueo automático del resto del mes.
- **Intercambios de turnos**: Flujo en dos pasos (aprobación del colega y aprobación del coordinador) con validación automática de restricciones.
- **Configuración**: Catálogo oficial de turnos y gestión/importación de días festivos.

## Turnos configurados

| Código | Turno | Horario | Horas |
| :--- | :--- | :--- | :---: |
| `GD`, `GD1`, `GD2` | Guardia Día / 1 / 2 | `08:00` – `20:00` | 12 h |
| `GN`, `GN1`, `GN2` | Guardia Noche / 1 / 2 | `20:00` – `08:00` | 12 h |
| `CI`, `AC`, `UCI`, `AD` | Turnos de Mañana (Lun–Sáb) | `08:00` – `14:00` | 6 h |
| `CN` | Turno de Mañana (Lun–Vie) | `08:00` – `14:00` | 6 h |
| `F` | Feriado (no laborado) | `08:00` – `14:00` | 6 h |
| `O` | Onomástico (Cumpleaños) | `08:00` – `14:00` | 6 h |
| `V` | Vacaciones | `08:00` – `13:00` | 5 h |
| `L` | Licencia / Permiso | `08:00` – `14:00` | 6 h |
| `DL` | Día Libre | `08:00` – `20:00` | 0 h |

## Ejecución

1. Instalar las dependencias listadas en `requirements.txt`.
2. Iniciar la aplicación ejecutando `python app.py`.
3. Abrir `http://127.0.0.1:5000` en el navegador.

## Pruebas automatizadas

```bash
pytest -v
```
