# Sauvegardes PostgreSQL ManageInk

## Ce qui existe déjà

ManageInk conserve des instantanés chiffrés par boutique dans les tables `manageink_sync_states`, `manageink_sync_events` et `manageink_sync_backups`. Ces copies facilitent la synchronisation et la récupération par boutique, mais elles résident dans la même instance PostgreSQL que les données commerciales. Elles ne remplacent pas une sauvegarde indépendante de la base entière.

## Export quotidien indépendant

Le job `backup_postgres.py` exécute `pg_dump` (format custom PostgreSQL 18), chiffre l'archive côté client avec Fernet, l'envoie vers un bucket S3-compatible (Cloudflare R2, AWS S3 ou équivalent), vérifie la présence et le checksum, puis applique une rétention de 30 jours.

Le Dockerfile utilise PostgreSQL 18 pour que `pg_dump` corresponde à la version actuelle de la base Render.

### Configuration du job Render

Créer un Cron Job dans le workspace ManageInk, dans la région Oregon, à partir du dépôt ManageInk :

- Runtime : Docker
- Dockerfile : `./Dockerfile.backup`
- Planning UTC : `0 3 * * *` (chaque jour à 03:00 UTC)
- Commande : laisser la commande du Dockerfile
- Instance : le plus petit plan Cron (512 MB suffit pour la base actuelle; augmenter si l'archive grossit)

Variables du job :

| Clé | Valeur |
|---|---|
| `DATABASE_URL` | URL interne de `crypt-data-base` (ne pas coller dans le dépôt) |
| `BACKUP_S3_ENDPOINT` | Endpoint S3 de votre compte/bucket |
| `BACKUP_S3_BUCKET` | Nom du bucket privé |
| `BACKUP_S3_ACCESS_KEY_ID` | Clé d'accès dédiée avec droits List/Get/Put/Delete limités au bucket |
| `BACKUP_S3_SECRET_ACCESS_KEY` | Secret de cette clé |
| `BACKUP_FERNET_KEY` | Clé Fernet aléatoire dédiée, à conserver aussi hors de Render |
| `BACKUP_S3_REGION` | `auto` pour Cloudflare R2, sinon région du fournisseur |
| `BACKUP_S3_PREFIX` | `manageink/postgres` |
| `BACKUP_RETENTION_DAYS` | `30` |

**Ne jamais mettre ces valeurs dans GitHub, dans les logs ou dans le navigateur.** Le secret Fernet est indispensable : sans lui, les archives chiffrées ne peuvent pas être restaurées. Conserver une copie sûre de la clé dans un gestionnaire de mots de passe ou un coffre séparé.

### Restauration

Pour un exercice, créer une base PostgreSQL de test séparée puis lancer le même conteneur avec :

- `RESTORE_DATABASE_URL` pointant uniquement vers la base de test
- `BACKUP_OBJECT_KEY` égal au nom exact de l'archive dans le bucket
- `RESTORE_TARGET_IS_NON_PRODUCTION=true`
- les mêmes variables S3 et `BACKUP_FERNET_KEY`

Commande de lancement : `python /app/restore_postgres_backup.py`.

Le script refuse de restaurer tant que la cible n'est pas explicitement déclarée comme non-production. Ne pas faire un exercice de restauration sur la base active.

## Coût et état d'activation

Le job n'est pas automatiquement provisionné par le dépôt : Render facture les Cron Jobs, avec un minimum de 1 USD par service et par mois. Le bucket S3 peut également avoir ses propres coûts. L'activation nécessite un bucket privé et ses identifiants. Aucun dump commercial n'est envoyé vers un service tiers avant cette configuration.

La base Render actuelle est encore sur le plan gratuit et affiche une expiration au 4 janvier 2027. Avant cette date, migrer vers un plan PostgreSQL payant ou migrer la base vers une nouvelle instance, après export et vérification d'une restauration.
