# Support Agent — Kit de Publication LinkedIn

Ce document contient 3 posts prêts à publier pour présenter **Support Agent**, une plateforme multi-agents de support client prête pour la production (Zero-Trust JWT, HITL, Zendesk v2, Eval CI 300 cas).

---

## Post 1 — Architecture Produit & Sécurité Zero-Trust (Focus Ingénierie)

Ce qui sépare une démo d'Agent IA d'un vrai produit en production tient en 4 questions :
1. **Qui parle à l'agent ?** → Authentification **JWT** stricte : le `customer_id` vient uniquement du jeton vérifié (`sub`), jamais du JSON client ni du LLM.
2. **Que se passe-t-il quand l'IA ne doit pas décider seule ?** → Règle financière **Human-in-the-Loop** (`<= $100` auto-approuvé, `> $100` en file superviseur RBAC) + escalade automatique sur colère, fraude ou score de confiance calculé `< 0.65`.
3. **Comment prouver que l'agent répond juste ?** → Contrôle de fidélité aux sources (*Contextual Grounding*) + suite CI bloquante sur **300 conversations bilingues (FR/EN)** dont **20 % de cas adversariaux** (prompt injections, tentatives de vol inter-clients, rétrofacturation, PII).
4. **Que voient les équipes en production ?** → Journal d'audit **append-only** masqué PII, latences **P50/P95 par agent**, coût par conversation et **connecteur CRM pluggable (Zendesk Support API v2)**.

Code open-source & démo interactive sur Docker / Hugging Face Spaces : `https://github.com/xtedBenoit/ai-support-agent`

#AIEngineering #MultiAgentSystems #ProductionAI #CyberSecurity #FastAPI #LLM

---

## Post 2 — Connecteur CRM Pluggable (Zendesk, Freshdesk, Webhooks Signés)

En entreprise, les conseillers support travaillent déjà dans leur CRM (**Zendesk**, Freshdesk, Jira…). L'IA ne doit pas créer un silo de plus.

Dans **Support Agent**, j'ai conçu une couche **CRMRegistry + CRMAdapter** découplée :
- **Déflection N0/N1** : les questions simples, le suivi et les petits retours `<= $100` sont résolus sans encombrer le helpdesk.
- **Escalade enrichie vers Zendesk API v2** : priorité SLA, intention, émotion détectée, score de confiance et transcription **déjà masquée PII** arrivent directement en note interne privée.
- **Webhooks bidirectionnels signés (HMAC-SHA256)** : quand un superviseur clôt le dossier dans Zendesk, notre backend synchronise l'état de manière idempotente — et dégrade proprement vers la file locale si le CRM externe ne répond pas.

#Zendesk #CRMIntegration #SoftwareArchitecture #CustomerSupport #BackendEngineering

---

## Post 3 — Bilingue FR/EN, Streaming SSE & Observabilité Temps Réel

Un bon support client IA doit être **transparent et réactif** :
- Détection native **Français / Anglais** avec bases documentaires parallèles (`ThreadPoolExecutor`).
- **Streaming SSE** en temps réel avec étapes de progression en direct et graphe d'exécution style X-Ray.
- **Mémoire longue multi-sessions** avec expiration TTL et droit à l'effacement RGPD (`DELETE /api/memory`).
- **Coût maîtrisé** : compatible **AWS Bedrock AgentCore** en production cloud et **FastAPI + Google Gemini 2.5 Flash** (avec fallback déterministe) pour des démos publiques à coût minimal.

#GenerativeAI #RAG #StreamingSSE #Observability #CloudArchitecture
