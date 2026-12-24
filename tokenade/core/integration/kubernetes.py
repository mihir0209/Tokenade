"""
Kubernetes sidecar mode for Tokenade.
"""
import re
import subprocess
import json
import logging
from typing import Optional, Dict, List, Any
from dataclasses import dataclass, field

import yaml

logger = logging.getLogger(__name__)

_SAFE_K8S_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$")


def _validate_k8s_arg(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("-") or not _SAFE_K8S_ARG_RE.match(value):
        raise ValueError(f"Invalid Kubernetes {label}: {value!r}")
    return value


@dataclass
class KubernetesConfig:
    """Kubernetes deployment configuration."""
    namespace: str = "default"
    image: str = "tokenade:latest"
    replicas: int = 1
    port: int = 9222
    bind_host: str = "127.0.0.1"
    session_mount_path: str = "/app/sessions"
    service_account: str = "tokenade"
    resource_requests: Dict[str, str] = field(default_factory=lambda: {"cpu": "100m", "memory": "128Mi"})
    resource_limits: Dict[str, str] = field(default_factory=lambda: {"cpu": "500m", "memory": "512Mi"})
    env_vars: Dict[str, str] = field(default_factory=dict)


class KubernetesManager:
    """Manage Tokenade deployments in Kubernetes."""

    def __init__(self, config: Optional[KubernetesConfig] = None):
        self.config = config or KubernetesConfig()
        self._kubectl_available = self._check_kubectl()

    def _check_kubectl(self) -> bool:
        """Check if kubectl is available."""
        try:
            subprocess.run(
                ["kubectl", "version", "--client"],
                capture_output=True,
                check=True,
                timeout=5,
            )
            return True
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
            return False

    def is_available(self) -> bool:
        """Check if kubectl is available."""
        return self._kubectl_available

    @staticmethod
    def _pod_security_context() -> Dict[str, Any]:
        return {"runAsNonRoot": True, "runAsUser": 1000, "fsGroup": 1000}

    @staticmethod
    def _container_security_context() -> Dict[str, Any]:
        return {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }

    def generate_deployment_yaml(self, session_configmap: Optional[str] = None) -> str:
        """Generate hardened Kubernetes Deployment YAML manifest using Secret volume."""
        cfg = self.config
        secret_name = session_configmap or "tokenade-sessions"

        container: Dict[str, Any] = {
            "name": "tokenade",
            "image": cfg.image,
            "args": ["proxy", "--host", cfg.bind_host, "--port", str(cfg.port)],
            "ports": [{"containerPort": cfg.port, "protocol": "TCP"}],
            "securityContext": self._container_security_context(),
            "resources": {
                "requests": {
                    "cpu": cfg.resource_requests.get("cpu", "100m"),
                    "memory": cfg.resource_requests.get("memory", "128Mi"),
                },
                "limits": {
                    "cpu": cfg.resource_limits.get("cpu", "500m"),
                    "memory": cfg.resource_limits.get("memory", "512Mi"),
                },
            },
            "livenessProbe": {
                "tcpSocket": {"port": cfg.port},
                "initialDelaySeconds": 5,
                "periodSeconds": 10,
            },
            "readinessProbe": {
                "tcpSocket": {"port": cfg.port},
                "initialDelaySeconds": 3,
                "periodSeconds": 5,
            },
            "volumeMounts": [
                {
                    "name": "sessions",
                    "mountPath": cfg.session_mount_path,
                    "readOnly": True,
                }
            ],
        }
        if cfg.env_vars:
            container["env"] = [
                {"name": str(key), "value": str(val)}
                for key, val in cfg.env_vars.items()
            ]

        manifest = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "tokenade",
                "namespace": cfg.namespace,
                "labels": {"app": "tokenade"},
            },
            "spec": {
                "replicas": cfg.replicas,
                "selector": {"matchLabels": {"app": "tokenade"}},
                "template": {
                    "metadata": {"labels": {"app": "tokenade"}},
                    "spec": {
                        "serviceAccountName": cfg.service_account,
                        "automountServiceAccountToken": False,
                        "securityContext": self._pod_security_context(),
                        "containers": [container],
                        "volumes": [
                            {
                                "name": "sessions",
                                "secret": {"secretName": secret_name},
                            }
                        ],
                    },
                },
            },
        }
        return yaml.safe_dump(manifest, sort_keys=False)

    def generate_sidecar_yaml(self, main_container_image: str, session_configmap: str) -> str:
        """Generate hardened YAML for Tokenade as a sidecar alongside a main app container."""
        cfg = self.config

        sidecar: Dict[str, Any] = {
            "name": "tokenade-sidecar",
            "image": cfg.image,
            "args": ["proxy", "--host", cfg.bind_host, "--port", str(cfg.port)],
            "ports": [{"containerPort": cfg.port, "protocol": "TCP"}],
            "securityContext": self._container_security_context(),
            "resources": {
                "requests": {
                    "cpu": cfg.resource_requests.get("cpu", "100m"),
                    "memory": cfg.resource_requests.get("memory", "128Mi"),
                },
                "limits": {
                    "cpu": cfg.resource_limits.get("cpu", "500m"),
                    "memory": cfg.resource_limits.get("memory", "512Mi"),
                },
            },
            "livenessProbe": {
                "tcpSocket": {"port": cfg.port},
                "initialDelaySeconds": 5,
                "periodSeconds": 10,
            },
            "readinessProbe": {
                "tcpSocket": {"port": cfg.port},
                "initialDelaySeconds": 3,
                "periodSeconds": 5,
            },
            "volumeMounts": [
                {
                    "name": "shared-sessions",
                    "mountPath": cfg.session_mount_path,
                    "readOnly": True,
                }
            ],
        }
        if cfg.env_vars:
            sidecar["env"] = [
                {"name": str(key), "value": str(val)}
                for key, val in cfg.env_vars.items()
            ]

        manifest = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "tokenade-sidecar",
                "namespace": cfg.namespace,
                "labels": {"app": "tokenade-sidecar"},
            },
            "spec": {
                "replicas": cfg.replicas,
                "selector": {"matchLabels": {"app": "tokenade-sidecar"}},
                "template": {
                    "metadata": {"labels": {"app": "tokenade-sidecar"}},
                    "spec": {
                        "serviceAccountName": cfg.service_account,
                        "automountServiceAccountToken": False,
                        "securityContext": self._pod_security_context(),
                        "containers": [
                            {
                                "name": "main-app",
                                "image": main_container_image,
                                "securityContext": self._container_security_context(),
                                "volumeMounts": [
                                    {
                                        "name": "shared-sessions",
                                        "mountPath": cfg.session_mount_path,
                                        "readOnly": True,
                                    }
                                ],
                            },
                            sidecar,
                        ],
                        "volumes": [
                            {
                                "name": "shared-sessions",
                                "secret": {"secretName": session_configmap},
                            }
                        ],
                    },
                },
            },
        }
        return yaml.safe_dump(manifest, sort_keys=False)

    def generate_service_yaml(self) -> str:
        """Generate Kubernetes Service YAML."""
        cfg = self.config
        manifest = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": "tokenade",
                "namespace": cfg.namespace,
                "labels": {"app": "tokenade"},
            },
            "spec": {
                "selector": {"app": "tokenade"},
                "ports": [
                    {
                        "name": "proxy",
                        "port": cfg.port,
                        "targetPort": cfg.port,
                        "protocol": "TCP",
                    }
                ],
                "type": "ClusterIP",
            },
        }
        return yaml.safe_dump(manifest, sort_keys=False)

    def generate_secret_yaml(self, session_files: Dict[str, str], name: str = "tokenade-sessions") -> str:
        """Generate Opaque Secret manifest for session files (preferred over ConfigMap)."""
        cfg = self.config
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": name,
                "namespace": cfg.namespace,
                "labels": {"app": "tokenade"},
            },
            "stringData": {str(k): str(v) for k, v in session_files.items()},
        }
        return yaml.safe_dump(manifest, sort_keys=False)

    def generate_configmap_yaml(self, session_files: Dict[str, str]) -> str:
        """Generate ConfigMap from files (prefer generate_secret_yaml for live session cookies)."""
        cfg = self.config
        manifest = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "tokenade-sessions",
                "namespace": cfg.namespace,
                "labels": {"app": "tokenade"},
            },
            "data": {str(k): str(v) for k, v in session_files.items()},
        }
        return yaml.safe_dump(manifest, sort_keys=False)

    def apply_manifests(self, yaml_content: str) -> bool:
        """Apply YAML manifests using kubectl apply -f -"""
        if not self._kubectl_available:
            logger.error("kubectl is not available")
            return False

        _validate_k8s_arg(self.config.namespace, "namespace")
        try:
            result = subprocess.run(
                ["kubectl", "apply", "-n", self.config.namespace, "-f", "-"],
                input=yaml_content,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            logger.info("Applied manifests: %s", result.stdout.strip())
            return True
        except subprocess.CalledProcessError as e:
            logger.error("Failed to apply manifests: %s", e.stderr)
            return False
        except subprocess.TimeoutExpired:
            logger.error("Timeout applying manifests")
            return False

    def get_deployment_status(self, name: str = "tokenade") -> Dict:
        """Get deployment status."""
        if not self._kubectl_available:
            return {"available": False, "error": "kubectl not available"}

        _validate_k8s_arg(name, "deployment name")
        _validate_k8s_arg(self.config.namespace, "namespace")
        try:
            result = subprocess.run(
                [
                    "kubectl", "get", "deployment",
                    "-n", self.config.namespace,
                    "-o", "json",
                    "--", name,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            data = json.loads(result.stdout)
            status = data.get("status", {})
            return {
                "available": True,
                "name": name,
                "replicas": status.get("replicas", 0),
                "ready_replicas": status.get("readyReplicas", 0),
                "available_replicas": status.get("availableReplicas", 0),
                "conditions": [
                    {
                        "type": c.get("type"),
                        "status": c.get("status"),
                        "message": c.get("message", ""),
                    }
                    for c in status.get("conditions", [])
                ],
            }
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            logger.error("Failed to get deployment status: %s", e)
            return {"available": False, "error": str(e)}

    def scale_deployment(self, replicas: int, name: str = "tokenade") -> bool:
        """Scale deployment."""
        if not self._kubectl_available:
            return False

        _validate_k8s_arg(name, "deployment name")
        _validate_k8s_arg(self.config.namespace, "namespace")
        if not isinstance(replicas, int) or isinstance(replicas, bool) or replicas < 0:
            raise ValueError(f"Invalid replica count: {replicas!r}")
        try:
            subprocess.run(
                [
                    "kubectl", "scale", "deployment",
                    f"--replicas={replicas}",
                    "-n", self.config.namespace,
                    "--", name,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            logger.info("Scaled deployment %s to %d replicas", name, replicas)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.error("Failed to scale deployment %s: %s", name, e)
            return False

    def delete_deployment(self, name: str = "tokenade") -> bool:
        """Delete deployment and associated service."""
        if not self._kubectl_available:
            return False

        _validate_k8s_arg(name, "deployment name")
        _validate_k8s_arg(self.config.namespace, "namespace")
        deleted = True
        for resource_type in ["deployment", "service"]:
            try:
                subprocess.run(
                    [
                        "kubectl", "delete", resource_type,
                        "-n", self.config.namespace,
                        "--ignore-not-found",
                        "--", name,
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                logger.error("Failed to delete %s %s: %s", resource_type, name, e)
                deleted = False

        if deleted:
            logger.info("Deleted deployment and service %s", name)
        return deleted

    def get_pods(self, name: str = "tokenade") -> List[Dict]:
        """List pods for the deployment."""
        if not self._kubectl_available:
            return []

        _validate_k8s_arg(name, "deployment name")
        _validate_k8s_arg(self.config.namespace, "namespace")
        try:
            result = subprocess.run(
                [
                    "kubectl", "get", "pods",
                    "-n", self.config.namespace,
                    "-l", f"app={name}",
                    "-o", "json",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            data = json.loads(result.stdout)
            pods = []
            for item in data.get("items", []):
                metadata = item.get("metadata", {})
                status = item.get("status", {})
                spec = item.get("spec", {})
                pods.append({
                    "name": metadata.get("name", ""),
                    "namespace": metadata.get("namespace", ""),
                    "status": status.get("phase", "Unknown"),
                    "pod_ip": status.get("podIP", ""),
                    "node_name": spec.get("nodeName", ""),
                    "restart_count": sum(
                        cs.get("restartCount", 0)
                        for cs in status.get("containerStatuses", [])
                    ),
                })
            return pods
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            logger.error("Failed to get pods: %s", e)
            return []

    def get_logs(self, pod_name: str, tail: int = 100) -> str:
        """Get logs from a pod."""
        if not self._kubectl_available:
            return ""

        _validate_k8s_arg(pod_name, "pod name")
        _validate_k8s_arg(self.config.namespace, "namespace")
        if not isinstance(tail, int) or isinstance(tail, bool) or tail < 0:
            raise ValueError(f"Invalid log tail count: {tail!r}")
        try:
            result = subprocess.run(
                [
                    "kubectl", "logs",
                    "-n", self.config.namespace,
                    "--tail", str(tail),
                    "--", pod_name,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return result.stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            logger.error("Failed to get logs for %s: %s", pod_name, e)
            return ""
