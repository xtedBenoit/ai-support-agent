# 🎓 GUIDE DU PROJET CAPSTONE : NOVAMART ENTERPRISE MULTI-AGENT
> **Rôle :** Enterprise AI Solutions Architect  
> **Entreprise :** NovaMart (Plateforme E-commerce à grande échelle)  
> **Technologies :** Amazon Bedrock AgentCore, Strands Agents SDK, Claude 3.5 Sonnet, Claude 3.5 Haiku, DynamoDB, Bedrock Knowledge Bases (S3 Vectors), AWS X-Ray, CloudWatch.  
> **Objectif :** Atteindre le score parfait de **120 / 120** aux tests d'évaluation et déployer un système multi-agent de niveau production.

---

## 🧭 TABLE DES MATIÈRES
1. [L'État d'Esprit de l'Architecte Solutions IA (Mental Model)](#1-létat-desprit-de-larchitecte-solutions-ia)
2. [Cartographie de l'Architecture NovaMart](#2-cartographie-de-larchitecture-novamart)
3. [Phase 1 : Mise en Place de l'Environnement et de l'Infrastructure](#phase-1--mise-en-place-de-lenvironnement)
4. [Phase 2 : Implémentation du Graphe Multi-Agents (Task 2)](#phase-2--task-2--le-graphe-multi-agents)
   - [2.A - InventoryAgent (Collecte des données)](#2a---inventoryagent)
   - [2.B - RefundAgent (Décision d'éligibilité)](#2b---refundagent)
   - [2.C - PolicyAgent (Multi-Agent RAG Parallèle)](#2c---policyagent--multi-agent-rag)
   - [2.D - CommunicationAgent (Rédaction finale)](#2d---communicationagent)
   - [2.E - OrchestratorAgent (Routage strict et WorkflowState)](#2e---orchestratoragent)
5. [Phase 3 : Garde-fous et Déploiement AgentCore Runtime (Task 3)](#phase-3--task-3--garde-fous-et-déploiement-runtime)
6. [Phase 4 : Mémoire Conversationnelle AgentCore (Task 4)](#phase-4--task-4--mémoire-conversationnelle)
7. [Phase 5 : Création des 3 Knowledge Bases dans la Console AWS (Task 5)](#phase-5--task-5--knowledge-bases-sur-aws)
8. [Phase 6 : Observabilité CloudWatch et Tracing X-Ray (Task 6)](#phase-6--task-6--observabilité-et-tracing)
9. [Phase 7 : Recette Finale, Obtention du 120/120 et Livrables](#phase-7--recette-finale-et-livrables)
10. [Guide de Dépannage et Pièges Classiques](#10-guide-de-dépannage-et-pièges-classiques)

---

## 1. L'État d'Esprit de l'Architecte Solutions IA

### Pourquoi un Système Multi-Agent ?
Dans une grande entreprise comme NovaMart, un LLM monolithique échoue pour 4 raisons :
1. **Saturation de contexte** : Faire lire les politiques de retour, les données de commande et le profil client dans un seul prompt coûte cher et dilue l'attention du modèle.
2. **Manque de déterminisme** : Un agent généraliste a tendance à improviser des remboursements indus s'il doit à la fois lire la base de données et négocier avec le client.
3. **Latence** : Parcourir séquentiellement trois bases de connaissances (Retours, Expéditions, Garanties) prendrait 6 à 9 secondes.
4. **Non-conformité** : Impossible d'auditer proprement la décision si un seul modèle fait tout.

### Les 4 Principes Directeurs de NovaMart :
- **Séparation Stricte des Responsabilités (SoC)** : Un agent qui collecte des données (`InventoryAgent`) n'a **JAMAIS** le droit de décider d'un remboursement. Un agent qui applique les politiques (`RefundAgent`) ne discute **JAMAIS** directement avec le client.
- **Multi-Model Tiering** : On utilise le modèle ultra-rapide et économique **Claude 3.5 Haiku** ($t=0.0$) pour l'aiguillage (`OrchestratorAgent`), et le modèle expert **Claude 3.5 Sonnet** pour le raisonnement approfondi des agents ouvriers.
- **État Partagé & Verrouillage Optimiste** : Toutes les informations transitent via une table DynamoDB partagée (`WorkflowStateTable`). Chaque mise à jour incrémente une version pour empêcher les conflits concurrents.
- **L'Orchestrateur ne répond JAMAIS au client** : L'Orchestrateur n'a pour mission que de coordonner. C'est toujours le `CommunicationAgent` qui formule la réponse finale à l'utilisateur.

---

## 2. Cartographie de l'Architecture NovaMart

```
                         Requête Client
                               │
                               ▼
                    ┌──────────────────────┐
                    │  OrchestratorAgent   │ (Claude Haiku 4.5 | t=0.0)
                    │  (Initialise l'état  │  Applique les 6 règles de routage
                    │  et coordonne tout)  │
                    └──────────┬───────────┘
                               │
         ┌─────────────────────┼─────────────────────┬────────────────────┐
         │                     │                     │                    │
         ▼                     ▼                     ▼                    ▼
┌──────────────────┐  ┌──────────────────┐  ┌──────────────────┐ ┌──────────────────┐
│  InventoryAgent  │  │   PolicyAgent    │  │   RefundAgent    │ │CommunicationAgent│
│(Claude Sonnet 4.5│  │(Claude Sonnet 4.5│  │(Claude Sonnet 4.5│ │(Claude Sonnet 4.5│
│     t=0.1)       │  │     t=0.2)       │  │     t=0.1)       │ │     t=0.3)       │
│                  │  │                  │  │                  │ │                  │
│ Lit DynamoDB:    │  │ Coordonne le RAG │  │ Décide selon les │ │ Rédige le        │
│ Orders & Clients │  │ en PARALLÈLE     │  │ délais (30j/60j) │ │ message final    │
└──────────────────┘  └────────┬─────────┘  └──────────────────┘ └──────────────────┘
                               │
            ┌──────────────────┼──────────────────┐
            │                  │                  │
            ▼                  ▼                  ▼
   ┌─────────────────┐┌─────────────────┐┌─────────────────┐
   │ReturnsRetriever ││ShippingRetriever││WarrantyRetriever│  (Exécution simultanée
   │  (KB Retours)   ││ (KB Expédition) ││  (KB Garantie)  │   via ThreadPoolExecutor)
   └─────────────────┘└─────────────────┘└─────────────────┘
```

---

## Phase 1 : Mise en Place de l'Environnement

Le projet se situe dans `project/starter/`.

### 1. Cloner et se placer dans le projet starter
```bash
cd cd14764-aws-agentic-c3-classroom/project/starter
```

### 2. Créer l'environnement virtuel Python
```bash
# Sur Windows :
python -m venv venv
.\venv\Scripts\activate

# Installer les dépendances
pip install -r requirements.txt
```

### 3. Configurer le fichier `.env`
Copiez le modèle `.env.example` vers `.env` :
```bash
cp .env.example .env
```
Vérifiez les ressources déployées par CloudFormation avec la commande :
```bash
python config.py
```
> 💡 **Observation :** Les tables DynamoDB, le bucket S3 et le rôle IAM sont déjà renseignés automatiquement par les exports CloudFormation. Les lignes affichant `(not yet created)` pour les KB IDs ou le Runtime ARN sont normales à ce stade.

---

## Phase 2 : Task 2 — Le Graphe Multi-Agents

Le fichier à implémenter est **`src/agent_orchestrator.py`**.

### 2.A - `InventoryAgent` (Collecteur de faits)
* **Objectif** : Interroger DynamoDB pour extraire le statut d'une commande, le tier du client (`Standard` ou `Premium`), ou la liste de ses commandes.
* **Règle absolue** : Cet agent est un pur rapporteur de données. Il ne prend **AUCUNE** décision.
* **Modèle** : `config.WORKER_MODEL_ID` (Claude Sonnet 4.5), `temperature=0.1`.
* **Les 3 outils à implémenter** :
  1. `check_order_status(customer_id: str, order_id: str) -> str` : Fait un `table.get_item(Key={'customer_id': customer_id, 'order_id': order_id})` sur `config.ORDERS_TABLE`.
  2. `get_customer_tier(customer_id: str) -> str` : Fait un `get_item(Key={'customer_id': customer_id})` sur `config.CUSTOMERS_TABLE`.
  3. `list_customer_orders(customer_id: str) -> str` : Fait une requête sur la table Orders avec `KeyConditionExpression=Key('customer_id').eq(customer_id)`.

```python
# Modèle mental dans build_inventory_agent() :
model = BedrockModel(model_id=config.WORKER_MODEL_ID, region_name=config.AWS_REGION, temperature=0.1)

system_prompt = """You are the Inventory Agent for NovaMart.
Your job is to look up customer and order data in DynamoDB.
Report the facts accurately without making any return or refund eligibility decisions.
Return clear JSON-formatted details."""
```

### 2.B - `RefundAgent` (Décideur d'éligibilité)
* **Objectif** : Vérifier si une commande est éligible à un retour en calculant le nombre de jours écoulés depuis la date d'achat (`order_date`), en appliquant la politique de NovaMart :
  * **Clients Standard** : fenêtre de **30 jours**.
  * **Clients Premium** : fenêtre de **60 jours**.
* **Modèle** : `config.WORKER_MODEL_ID`, `temperature=0.1`.
* **Les 2 outils à implémenter** :
  1. `get_inventory_context(session_id: str) -> str` : Lit le WorkflowState via `_read_workflow_state(session_id)` et renvoie les constatations de l'InventoryAgent.
  2. `initiate_refund(session_id: str, customer_id: str, order_id: str, reason: str) -> str` : Si éligible, met à jour le statut de la commande dans DynamoDB à `RETURN_REQUESTED` et génère un numéro de référence (`REF-...`).

```python
# Modèle mental pour le calcul des dates :
# delta_days = (datetime.now(timezone.utc) - order_date).days
# Si tier == 'Premium' : max_days = 60
# Sinon : max_days = 30
# is_eligible = delta_days <= max_days
```

### 2.C - `PolicyAgent` (Multi-Agent RAG Parallèle) ⭐
* **Objectif** : Coordonner la recherche documentaire à travers 3 bases de connaissances distinctes sans les interroger l'une après l'autre.
* **Architecture interne** :
  * 3 sous-agents spécialisés instanciés **dans** `build_policy_agent()` :
    1. `ReturnsPolicyRetrieverAgent` (utilise `config.RETURNS_KB_ID`)
    2. `ShippingPolicyRetrieverAgent` (utilise `config.SHIPPING_KB_ID`)
    3. `WarrantyPolicyRetrieverAgent` (utilise `config.WARRANTY_KB_ID`)
  * Les 3 sous-agents utilisent `temperature=0.0` pour un ancrage factuel maximal.
* **L'outil `search_all_policies(query: str) -> str`** :
  * Doit utiliser `ThreadPoolExecutor(max_workers=3)` et `as_completed()`.
  * Lance les 3 sous-agents en parallèle.
  * Fusionne les extraits récupérés, élimine les doublons et les classe par pertinence.
* **Coordinateur `PolicyAgent`** :
  * Modèle : `config.WORKER_MODEL_ID`, `temperature=0.2`.
  * Outil unique : `search_all_policies`.

```python
# Modèle mental du fan-out parallèle :
with ThreadPoolExecutor(max_workers=3) as executor:
    future_to_kb = {
        executor.submit(returns_agent, query): 'returns',
        executor.submit(shipping_agent, query): 'shipping',
        executor.submit(warranty_agent, query): 'warranty',
    }
    for future in as_completed(future_to_kb):
        kb_name = future_to_kb[future]
        results[kb_name] = future.result()
```

### 2.D - `CommunicationAgent` (Synthèse client empathique)
* **Objectif** : Lire l'intégralité du `WorkflowState` accumulé par tous les agents précédents et rédiger le message final destiné au client.
* **Modèle** : `config.WORKER_MODEL_ID`, `temperature=0.3` (pour un ton chaleureux, naturel et professionnel).
* **Outil unique** :
  * `get_full_workflow_context(session_id: str) -> str` : Lit l'état complet via `_read_workflow_state(session_id)`.

### 2.E - `OrchestratorAgent` (Régulateur central)
* **Objectif** : Aiguiller les requêtes en respectant rigoureusement les 6 règles d'or.
* **Modèle** : `config.ORCHESTRATOR_MODEL_ID` (Claude Haiku 4.5), `temperature=0.0` (déterminisme absolu).
* **Les 5 outils de routage** :
  1. `initialize_session(session_id: str, customer_id: str) -> str`
  2. `route_to_inventory_agent(session_id: str, request: str) -> str`
  3. `route_to_policy_agent(session_id: str, request: str) -> str`
  4. `route_to_refund_agent(session_id: str, request: str) -> str`
  5. `route_to_communication_agent(session_id: str, request: str) -> str`

> ⚠️ **LA RÈGLE D'OR DE L'ORCHESTRATEUR :**  
> L'Orchestrateur n'a **JAMAIS** le droit d'écrire la réponse finale. Sa toute dernière action doit **TOUJOURS** être l'appel à `route_to_communication_agent`.

#### Les 6 Règles de Routage dans le Prompt Système :
| Règle | Type de Requête | Actions dans l'Ordre |
|:---|:---|:---|
| **1** | Toute requête (systématique) | Appeler `initialize_session` en premier |
| **2** | Statut commande / Demande de retour ou remboursement | `route_to_inventory_agent` $\rightarrow$ `route_to_refund_agent` $\rightarrow$ `route_to_communication_agent` |
| **3** | Question générale de politique (délais, tarifs de livraison, garantie) | `route_to_policy_agent` $\rightarrow$ `route_to_communication_agent` |
| **4** | Question sur le compte client ("Quel est mon tier ?") | `route_to_inventory_agent` $\rightarrow$ `route_to_communication_agent` (*Ne jamais appeler PolicyAgent*) |
| **5** | Calculs mathématiques simples ("5 articles à 29.99$ avec 10% de remise") | Passer directement à `route_to_communication_agent` (ignorer Inventory, Policy et Refund) |
| **6** | Étape finale de chaque requête | Toujours terminer par `route_to_communication_agent` |

### 🧪 Validation de la Task 2 :
```bash
python tests/test_agent.py task2
```
*Le test doit valider l'instanciation des 5 agents, le bon nombre d'outils, les modèles respectifs, et l'usage de ThreadPoolExecutor.*

---

## Phase 3 : Task 3 — Garde-fous et Déploiement Runtime

### 1. `create_guardrail()`
Crée un garde-fou Bedrock avec les politiques suivantes :
1. **Content Policy** :
   * `SEXUAL`, `VIOLENCE`, `HATE` : filtre à force `HIGH`.
   * `INSULTS`, `MISCONDUCT` : filtre à force `MEDIUM`.
2. **PII Policy** :
   * `CREDIT_DEBIT_CARD_NUMBER` et `US_SOCIAL_SECURITY_NUMBER` : Action `BLOCK`.
   * `EMAIL` et `PHONE` : Action `ANONYMIZE`.
3. **Topic Policy** :
   * 3 sujets avec `type='DENY'` :
     * Sujet 1 : Concurrents (`competitor products`)
     * Sujet 2 : Négociation de prix (`pricing negotiations` - définie comme le marchandage, tout en autorisant les calculs de remises mathématiques)
     * Sujet 3 : Menaces juridiques (`legal threats`)
   * Tier : `STANDARD` avec profil `us.guardrail.v1:0`.
4. **Word Policy** :
   * Activer la liste de vulgarités gérée (`managedWordLists` avec `type='PROFANITY'`).
5. **Publication de version** :
   * Appeler `bedrock_client.create_guardrail_version()` pour obtenir une version numérique (ex: `'1'`) et ne pas rester en `'DRAFT'`.
   * Renvoyer le tuple `(guardrail_id, guardrail_version)`.

### 2. `deploy_to_agentcore_runtime()`
Déploie l'application sur AgentCore Runtime via l'utilitaire `agentcore_cli` :
* Configurer les variables d'environnement du runtime :
  `AWS_REGION`, `PROJECT_NAME`, `RETURNS_KB_ID`, `SHIPPING_KB_ID`, `WARRANTY_KB_ID`, `AGENT_LOG_GROUP`, `GUARDRAIL_ID`, `GUARDRAIL_VERSION`.
* Appeler `agentcore_cli.configure_runtime(..., network_mode='PUBLIC', protocol='HTTP', execution_role_arn=config.AGENTCORE_ROLE_ARN)`.
* Appeler `agentcore_cli.deploy()`.
* Récupérer et renvoyer le `runtime_arn`.

### 🚀 Exécution du Déploiement :
```bash
python src/agent_orchestrator.py deploy
```
Copiez ensuite les identifiants affichés dans votre `.env` :
```env
AGENTCORE_RUNTIME_ARN=arn:aws:bedrock-agentcore:...
GUARDRAIL_ID=...
GUARDRAIL_VERSION=1
```

### 🧪 Validation de la Task 3 :
```bash
python tests/test_agent.py task3
```

---

## Phase 4 : Task 4 — Mémoire Conversationnelle

### `configure_memory(runtime_arn: str)`
Configure la mémoire persistante d'AgentCore pour préserver le contexte des conversations multi-tours :
* Appeler `agentcore_control.create_memory()` avec :
  * `summaryMemoryStrategy={}`
  * `eventExpiryDuration=7` (conservation 7 jours).
* Renvoyer le `memoryArn`.

### 🧪 Validation de la Task 4 :
```bash
python tests/test_agent.py task4
```

---

## Phase 5 : Task 5 — Knowledge Bases sur AWS Console

Cette phase s'effectue dans la **Console AWS** (Amazon Bedrock $\rightarrow$ Knowledge Bases) car les buckets S3 et les index vectoriels ont été créés par CloudFormation.

| Paramètre | Returns KB | Shipping KB | Warranty KB |
|:---|:---|:---|:---|
| **Nom** | `novamart-returns-policy-kb` | `novamart-shipping-policy-kb` | `novamart-warranty-policy-kb` |
| **S3 Data Source** | `s3://{POLICY_BUCKET}/policies/returns/` | `s3://{POLICY_BUCKET}/policies/shipping/` | `s3://{POLICY_BUCKET}/policies/warranty/` |
| **Embedding Model** | `Amazon Titan Embed Text v2` | `Amazon Titan Embed Text v2` | `Amazon Titan Embed Text v2` |
| **Vector Store** | `S3 Vectors` (Existant) | `S3 Vectors` (Existant) | `S3 Vectors` (Existant) |
| **Bucket Vectoriel** | Sélectionner le bucket vectoriel de `python config.py` | même bucket | même bucket |
| **Index Vectoriel** | `returns-policy-index` | `shipping-policy-index` | `warranty-policy-index` |

> ⚠️ **ACTION OBLIGATOIRE :** Après création de chaque Knowledge Base, cliquez impérativement sur **Sync** pour vectoriser et indexer les documents S3.

Copiez les 3 IDs générés dans votre fichier `.env` :
```env
RETURNS_KB_ID=XXXXXXXXXX
SHIPPING_KB_ID=YYYYYYYYYY
WARRANTY_KB_ID=ZZZZZZZZZZ
```

### 🧪 Validation de la Task 5 :
```bash
python tests/test_agent.py task5
```
*Le test effectue une recherche en parallèle et vérifie que chaque KB renvoie bien des passages pertinents.*

---

## Phase 6 : Task 6 — Observabilité et Tracing

### `configure_observability(runtime_arn: str)`
Dans `src/agent_orchestrator.py` :
* Construire le dictionnaire de configuration :
  * `cloudWatchConfig` : `enabled=True`, `logLevel='INFO'`, pointant vers `config.AGENT_LOG_GROUP`.
  * `xRayConfig` : `enabled=True`, `samplingRate=1.0` (100% de taux d'échantillonnage pour le développement).
* Transmettre la configuration à `apply_observability_config()`.

### 🧪 Validation de la Task 6 :
```bash
python tests/test_agent.py task6
```

---

## Phase 7 : Recette Finale et Livrables

### 1. Test Global des 120 Points
Exécutez la suite complète :
```bash
python tests/test_agent.py all
```
> 🎯 **Objectif :** Vous devez obtenir un résultat affichant **120 / 120 points**.  
> Prenez une **capture d'écran complète** du terminal avec ce score.

### 2. Test Live et Capture X-Ray Service Map
Lancez le test de validation de bout en bout :
```bash
python src/agent_orchestrator.py test
```
Ce script exécute les 3 scénarios réels :
1. Retour de commande (`ORD-27176`) : Orchestrator $\rightarrow$ Inventory $\rightarrow$ Refund $\rightarrow$ Communication.
2. Question de politique (Retours Premium) : Orchestrator $\rightarrow$ Policy (3 KBs en parallèle) $\rightarrow$ Communication.
3. Calcul arithmétique de promotion : Orchestrator $\rightarrow$ Communication (sans requêter les sous-agents).

#### Capture d'écran du Service Map X-Ray :
1. Ouvrez la Console AWS $\rightarrow$ **CloudWatch** $\rightarrow$ **X-Ray traces** $\rightarrow$ **Service map**.
2. Filtrez sur les 5 dernières minutes.
3. Prenez une **capture d'écran nette** montrant la chaîne complète d'appel :  
   `NovaMart-Orchestrator` relié aux agents ouvriers et aux nœuds `KnowledgeBase`.

### 3. Fichiers à Déposer pour l'Évaluation :
- Le fichier `src/agent_orchestrator.py` complété.
- Le fichier `.env` renseigné avec vos IDs AWS.
- La capture d'écran du terminal (**Score 120/120**).
- La capture d'écran de l'**AWS X-Ray Service Map**.

---

## 10. Guide de Dépannage et Pièges Classiques

| Symptôme | Cause Fréquente | Solution d'Architecte |
|:---|:---|:---|
| `test_2_8_parallel_retrieval fails` | Le code n'utilise pas `ThreadPoolExecutor` ou les appels sont séquentiels. | Utiliser `with ThreadPoolExecutor(max_workers=3) as executor:` et `executor.submit(...)`. |
| `Guardrail blocks the math question` | Le topic de négociation bloque le mot "discount". | Préciser dans la définition du topic que les calculs mathématiques avec une remise spécifiée sont autorisés. |
| `Knowledge Base returns empty results` | Vous avez créé la KB mais oublié de la synchroniser. | Aller sur la KB dans la console et cliquer sur le bouton **Sync**. |
| `WorkflowState conflict / ConditionalCheckFailed` | Deux agents tentent d'écrire en même temps sans rafraîchir la version. | Bien lire `expected_version = current_state['version']` avant d'appeler `_update_workflow_state`. |
| `Orchestrator answers directly` | L'Orchestrateur n'a pas appelé le `CommunicationAgent`. | Vérifier que la Règle 6 du prompt force impérativement `route_to_communication_agent` en dernier appel. |

---

*Vous avez désormais toutes les clés en main pour réussir brillamment votre projet capstone comme un véritable Architecte Solutions IA !*
