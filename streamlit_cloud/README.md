# Version en ligne : Streamlit Community Cloud

`streamlit_app.py` est une interface web de la même pipeline que l'interface locale (`webapp/`) : lecture de l'article,
traduction, règles éditoriales de la revue, création d'un **brouillon** WordPress (jamais de publication).

## Différences avec la version locale

| | Version locale (`python -m webapp`) | Version en ligne (Streamlit Cloud) |
|---|---|---|
| Traduction | Gemini / ChatGPT dans un navigateur connecté à un compte | **API** de Gemini (clé `GEMINI_API_KEY`), OpenAI en secours (`OPENAI_API_KEY`) : `llm_api.py` |
| Identifiants WordPress | `wp_credentials.json` / `wp_token.json`, saisis une fois dans Réglages | **saisis par chaque personne dans la page** (nom d'utilisateur WordPress + mot de passe d'application) ; gardés dans sa session seulement, jamais écrits sur le serveur |
| Liste des articles, état | `input/articles.csv`, base `state-<site>.db` | saisie dans la page ; rien n'est conservé après un redémarrage (résultats à télécharger) |
| Accès | cet ordinateur seulement | toute personne qui a l'adresse : **mettre `APP_PASSWORD`** |

Pourquoi l'API : sur le serveur, il n'y a ni Chrome ni écran, et Google refuse la connexion à un compte dans un
navigateur piloté. La clé d'API Gemini se crée gratuitement sur https://aistudio.google.com/apikey (le niveau gratuit
a des quotas ; un article long peut demander un compte payant). Les modèles sont essayés **dans l'ordre** : quand l'un
n'a plus de quota (erreur 429), le suivant prend le relais tout de suite. Par défaut : `gemini-3.8-flash`,
`gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-flash-latest`, des modèles Flash à niveau gratuit (les modèles « Pro »
n'ont pas de quota gratuit). Cette liste se change avec `GEMINI_MODEL` (noms séparés par des virgules) ou `[llm] api_models`
dans `config.toml`.

Le repli « navigateur » de l'extraction (pages en JavaScript ou qui bloquent les robots) n'existe pas en ligne : une
telle page donne une erreur ; la copier dans un fichier `.md` et le déposer dans la page.

## Déployer

1. Pousser la branche `prod_streamlit_cloud` sur GitHub (compte avec droits d'administration sur le dépôt).
2. Sur https://share.streamlit.io : **Create app** > dépôt, branche `prod_streamlit_cloud`, fichier principal
   **`streamlit_cloud/streamlit_app.py`**.
3. **Advanced settings** : Python 3.12 ; dans **Secrets**, coller le contenu de
   [`secrets.toml.example`](secrets.toml.example) rempli (au minimum `APP_PASSWORD` et `GEMINI_API_KEY`).
   Les identifiants WordPress ne vont pas dans les secrets : chaque personne se connecte dans la page avec son nom d'utilisateur WordPress et son mot de passe d'application.
4. **Deploy**. Les secrets se modifient ensuite dans *App settings > Secrets* (l'application redémarre).

Les dépendances viennent de [`requirements.txt`](requirements.txt) **de ce dossier** : placé à côté du point d'entrée,
il passe avant `environment.yml` et `requirements.txt` de la racine, qui restent ceux du développement local et des
paquets portables (avec Playwright et FastAPI, inutiles ici). Le réglage de Streamlit est dans `.streamlit/config.toml`
à la racine du dépôt (Community Cloud lance toujours l'application depuis la racine).

Compte WordPress : chaque personne qui traduit utilise son propre compte, avec un mot de passe d'application
(Utilisateurs > Profil > « Mots de passe d'application »). Un compte **Contributeur** est recommandé : WordPress lui-même
l'empêche de publier. Les identifiants ne sont pas enregistrés sur le serveur ; ils disparaissent à la fermeture de la
page (bouton « Se déconnecter » dans la barre latérale).

Remarque : sur Streamlit Community Cloud, la page est accessible à qui a l'adresse ; `APP_PASSWORD` limite l'accès, mais
chaque personne connectée crée des brouillons sous son propre compte WordPress.

## Essayer en local

```powershell
python -m venv .venv-cloud
.venv-cloud\Scripts\python -m pip install -r streamlit_cloud/requirements.txt
copy streamlit_cloud\secrets.toml.example .streamlit\secrets.toml   # puis le remplir (fichier exclu de Git)
.venv-cloud\Scripts\streamlit run streamlit_cloud/streamlit_app.py
```

Tests (faux réseau) : `python -m unittest test_streamlit_cloud`.
