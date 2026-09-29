import os
from pathlib import Path

HOME_DIR = Path(os.path.expanduser("~"))
BASE_DIR = Path(__file__).resolve().parent
BASE_PARENT_DIR = Path(__file__).resolve().parent.parent

# Targe microservice and its utilities directories
TARGET_MICROSERVICES = BASE_PARENT_DIR / "SREGym-applications"

# Cache directories
CACHE_DIR = Path(os.environ.get("SREGYM_CACHE_DIR", HOME_DIR / "cache_dir"))
LLM_CACHE_FILE = CACHE_DIR / "llm_cache.json"

# Cluster baseline state snapshot (captured from a fresh cluster)
CLUSTER_BASELINE_STATE_FILE = CACHE_DIR / "cluster_baseline_state.json"

# Fault scripts
FAULT_SCRIPTS = BASE_DIR / "generators" / "fault" / "script"

# Metadata files
SOCIAL_NETWORK_METADATA = BASE_DIR / "service" / "metadata" / "social-network.json"
SOCIAL_NETWORK_IMAGE_VALUES = BASE_DIR / "service" / "apps" / "values" / "social-network-images.yaml"
HOTEL_RES_METADATA = BASE_DIR / "service" / "metadata" / "hotel-reservation.json"
PROMETHEUS_METADATA = BASE_DIR / "service" / "metadata" / "prometheus.json"
LOKI_METADATA = BASE_DIR / "service" / "metadata" / "loki.json"
TRAIN_TICKET_METADATA = BASE_DIR / "service" / "metadata" / "train-ticket.json"
ASTRONOMY_SHOP_METADATA = BASE_DIR / "service" / "metadata" / "astronomy-shop.json"
TIDB_METADATA = BASE_DIR / "service" / "metadata" / "tidb-with-operator.json"
FLIGHT_TICKET_METADATA = BASE_DIR / "service" / "metadata" / "flight-ticket.json"
FLEET_CAST_METADATA = BASE_DIR / "service" / "metadata" / "fleet-cast.json"
BLUEPRINT_HOTEL_RES_METADATA = BASE_DIR / "service" / "metadata" / "blueprint-hotel-reservation.json"
AGENTIC_RAG_PLATFORM_METADATA = BASE_DIR / "service" / "metadata" / "agentic-rag-platform.json"
AGENTIC_RETRY_PLATFORM_METADATA = BASE_DIR / "service" / "metadata" / "agentic-retry-platform.json"

# Khaos DaemonSet
KHAOS_DS = BASE_DIR / "service" / "khaos.yaml"

# MCP Server
MCP_SERVER_K8S = BASE_PARENT_DIR / "mcp_server" / "k8s"
