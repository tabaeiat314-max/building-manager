"""Generate SETTINGS_ENCRYPTION_KEY for .env (Fernet key).

Usage:  python -m scripts.generate_settings_key
Put the printed line in the server .env ONLY. It encrypts the Bale
token / webhook secret / AI key stored in the database; losing or
changing it means the manager must re-enter those secrets in settings.
"""
from cryptography.fernet import Fernet

if __name__ == "__main__":
    print("SETTINGS_ENCRYPTION_KEY=" + Fernet.generate_key().decode())
