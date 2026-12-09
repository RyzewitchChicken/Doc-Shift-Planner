# Planificador de Turnos Médicos

Aplicación web en Flask (español) para planificar los turnos mensuales de un departamento médico.

## Turnos configurados
- **M — Mañana**: `08:00` – `14:00` (6 h)
- **T — Tarde**: `14:00` – `20:00` (6 h)
- **D — Día**: `08:00` – `20:00` (12 h)
- **N — Noche**: `20:00` – `08:00` (12 h)

## Puesta en marcha

```powershell
# Crear y activar entorno virtual (Windows)
& "C:\Users\Sherox\AppData\Local\Programs\Python\Python313\python.exe" -m venv .venv
.\.venv\Scripts\Activate.ps1

# Instalar dependencias
.\.venv\Scripts\pip.exe install -r requirements.txt

# Iniciar servidor Flask
.\.venv\Scripts\python.exe app.py
```

Luego abre `http://127.0.0.1:5000` en tu navegador.

### Acceso inicial (Coordinador / Admin)
- **Correo:** `admin@hospital.local`
- **Contraseña:** `admin123`

## Ejecutar pruebas automatizadas

```powershell
.\.venv\Scripts\pytest.exe -v
```
