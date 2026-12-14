import os.path
import json
import traceback
import time
import textwrap
import base64
import re

from kubernetes import config as k8scfg, client as k8s
from typing import Dict, Any, List, Mapping, Optional, Union, Literal
from pprint import pprint
import logging

from kubernetes.client import V1Container, V1KeyToPath

from natsprovider.apptainer_cmd_builder import (
    ApptainerCmdBuilder,
    ContainerSpec,
    volumes,
    BuildConfig,
    NetworkConfig,
)
from natsprovider.apptainer_cmd_builder.volumes import BaseVolume, make_token_volume
from natsprovider.interlink import deserialize_kubernetes

StaticVolKey = Literal["volume_name", "items"]

KUBERNETES_WAS_CONFIGURED = False


def _create_static_volume_dict(
    volume_source_by_name: Dict[str, Dict[StaticVolKey, Any]],
    volume_definitions: List[Union[k8s.V1ConfigMap, k8s.V1Secret]],
    build_config: BuildConfig,
):
    """
    Internal. Creates a dictionary mapping the name of each volume to a StaticVolume object that can then
    be mounted in containers with .mount(<path>).

    volume_source_by_name: maps the volume name to the VolumeSource (the pointer to the Volume in the PodSpec)
    volume_definitions: List of configMap or secret objects

    """

    # Service function to resolve the correct key to retrieve either binary or ascii data from ConfigMaps and Secrets
    def get_data(vol, dtype: Literal["string", "binary"]):
        if vol is None:
            return {}
        if isinstance(vol, k8s.V1ConfigMap):
            return dict(string=vol.data, binary=vol.binary_data)[dtype] or {}
        if isinstance(vol, k8s.V1Secret):
            return dict(string=vol.string_data, binary=vol.data)[dtype] or {}
        raise TypeError(f"Expected volume of type {type(vol)}")

    # Service function to resolve the KeyToPath data structure by name
    def _resolve_key2path(key2paths: List[V1KeyToPath], key: str) -> str:
        for item in key2paths:
            if item.key == key:
                return item.path

    return {
        volume_source_by_name[vol.metadata.name]["volume_name"]: volumes.StaticVolume(
            **build_config.base_volume_config(),
            config={
                _resolve_key2path(
                    volume_source_by_name[vol.metadata.name]["items"], k
                ): volumes.AsciiFileSpec(content=v)
                for k, v in get_data(vol, "string").items()
            },
            binaries={
                _resolve_key2path(
                    volume_source_by_name[vol.metadata.name]["items"], k
                ): volumes.BinaryFileSpec(content=base64.b64decode(v.encode("ascii")))
                for k, v in get_data(vol, "binary").items()
            },
        )
        for vol in volume_definitions
        if vol.metadata.name in volume_source_by_name.keys()
    }


def _create_token_volume_dict(
    pod: k8s.V1Pod,
    build_config: BuildConfig,
):
    """
    Internal. Creates a token volume, retrieving information from the cluster itself.

    Warning. This function assumes the plugin is running within **the same cluster
    **as the submitted pod**.
    When using the plugin through the job-script mechanism for a third party cluster,
    the information retrieved is most likely incorrect.
    """
    global KUBERNETES_WAS_CONFIGURED
    if KUBERNETES_WAS_CONFIGURED is False:
        k8scfg.load_incluster_config()
        KUBERNETES_WAS_CONFIGURED = True

    # Retrieve the token names from pod spec
    token_names = [
        volume.name
        for volume in pod.spec.volumes or []
        if volume.name.startswith("kube-api-access-") and volume.projected is not None
    ]

    # Handles cases where token is not mounted
    if len(token_names) == 0:
        return {}

    # Retrieve audiences from the token of this service
    with open("/var/run/secrets/kubernetes.io/serviceaccount/token") as token_file:
        token = token_file.read().strip()
        _, payload, _ = token.split(".")
        padding = "=" * (-len(payload) % 4)  # Add padding if necessary
        payload_decoded = json.loads(
            base64.urlsafe_b64decode(payload + padding).decode("utf-8")
        )
        audiences = payload_decoded.get(
            "aud", ["https://kubernetes.default.svc.cluster.local"]
        )

    # Retrieve the certificate for the cluster api server
    with open("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt") as f:
        certificate = f.read()

    # Create the token request body
    token_request = k8s.AuthenticationV1TokenRequest(
        spec=k8s.V1TokenRequestSpec(
            audiences=audiences,
            expiration_seconds=3 * 24 * 3600,
            bound_object_ref=k8s.V1BoundObjectReference(
                api_version="v1",
                kind="Pod",
                name=pod.metadata.name,
                uid=pod.metadata.uid,
            ),
        )
    )

    # Submit the token request (with retrial)
    MAX_ATTEMPTS = 3
    for attempt in range(MAX_ATTEMPTS):
        try:
            resp = k8s.CoreV1Api().create_namespaced_service_account_token(
                name=pod.spec.service_account_name,
                namespace=pod.metadata.namespace,
                body=token_request,
            )
            break
        except Exception as e:
            logging.getLogger("from_kubernetes").warning(
                f"Attempt {attempt + 1} to retrieve token for pod {pod.metadata.name} failed with error: {e}"
            )
            if attempt == MAX_ATTEMPTS - 1:
                logging.getLogger("from_kubernetes").error(
                    f"Failed to retrieve token for pod {pod.metadata.name} after {MAX_ATTEMPTS} attempts. No token will be provided."
                )
                logging.getLogger("from_kubernetes").error(traceback.format_exc())
                return {}
            else:
                time.sleep(1.0)

    return {
        name: make_token_volume(
            token=resp.status.token,
            namespace=pod.metadata.namespace,
            certificate=certificate,
            build_config=build_config,
        )
        for name in token_names
    }


def _create_etc_hosts_volume_dict(
    pod: k8s.V1Pod,
    build_config: BuildConfig,
):
    """
    Internal. Creates a volume for /etc/hosts, retrieving information from the cluster itself.
    """
    # Retrieve the annotation for the hosts file
    lines = [f"{ha.ip} {' '.join(ha.hostnames)}" for ha in pod.spec.host_aliases or []]
    if len(lines) == 0:
        return {}

    # Create the volume
    return {
        "etc-hosts": volumes.StaticVolume(
            **build_config.base_volume_config(),
            config={"hosts": volumes.AsciiFileSpec(content="\n".join(lines + [""]))},
        )
    }


def _make_pod_volume_struct(
    pod: k8s.V1Pod,
    containers_raw: List[Dict[str, Any]],
    setup_network: bool,
    build_config: BuildConfig,
):
    """
    Internal. Create a dictionary mapping the volume name to a BaseVolume object that can then be mounted
    in containers with .mount(<path>).
    """
    # Count the number of times volumes appear, this is mainly relevant to emptyDirs
    volumes_counts = {}
    for container in (pod.spec.containers or []) + (pod.spec.init_containers or []):
        for volume_mount in container.volume_mounts or []:
            if volume_mount.name not in volumes_counts:
                volumes_counts[volume_mount.name] = 0
            volumes_counts[volume_mount.name] += 1

    pprint(volumes_counts)

    # empty_dirs = [v for c in containers_raw for v in (c if c is not None else []).get('emptyDirs') or []]
    empty_dirs = [v.name for v in pod.spec.volumes if v.empty_dir is not None]
    pprint(empty_dirs)

    empty_dirs = {
        k: volumes.ScratchArea(**build_config.base_volume_config())
        if volumes_counts.get(k, 0) <= 1
        else volumes.make_empty_dir(build_config)
        for k in set(empty_dirs)
    }

    # Create a mapping for configmaps from the pod.spec.volumes structure: {cfgmap.name: cfgmap}
    config_maps = _create_static_volume_dict(
        volume_source_by_name={
            str(v.config_map.name): {"volume_name": v.name, "items": v.config_map.items}
            for v in (pod.spec.volumes or [])
            if v is not None and v.config_map is not None
        },
        volume_definitions=[
            deserialize_kubernetes(cm_raw, "V1ConfigMap")
            for container in containers_raw
            for cm_raw in container.get("configMaps") or []
        ],
        build_config=build_config,
    )

    # Create a mapping for secrets from the pod.spec.volumes structure: {secret.name: secret}
    secrets = _create_static_volume_dict(
        volume_source_by_name={
            str(v.secret.secret_name): {"volume_name": v.name, "items": v.secret.items}
            for v in (pod.spec.volumes or [])
            if v is not None and v.secret is not None
        },
        volume_definitions=[
            deserialize_kubernetes(cm_raw, "V1Secret")
            for container in containers_raw
            for cm_raw in container.get("secrets") or []
        ],
        build_config=build_config,
    )

    fuse_vol = {
        vol_name: volumes.FuseVolume(
            fuse_mount_script=ann_val, **build_config.base_volume_config()
        )
        for ann_key, ann_val in (pod.metadata.annotations or {}).items()
        for vol_name in re.findall(r"fuse.vk.io/([\w-]+)", ann_key)
    }

    cvmfs = {
        vol_name: volumes.BaseVolume(
            host_path_override="/cvmfs", **build_config.base_volume_config()
        )
        for ann_key, ann_val in (pod.metadata.annotations or {}).items()
        for vol_name in re.findall(r"cvmfs.vk.io/([\w-]+)", ann_key)
    }

    slurm_vol = {
        f"slurm_vol_{i_path}": volumes.BaseVolume(
            host_path_override=path, **build_config.base_volume_config()
        )
        for i_path, path in enumerate(build_config.volumes.slurm_paths)
    }
    logging.getLogger("from_kubernetes").debug(
        f"SLURM volumes: { {k: v.host_path_override for k, v in slurm_vol.items()} }"
    )

    _provide_token = all(
        (
            pod.spec.service_account_name is not None,
            setup_network,
            build_config.network.allowed,
            build_config.network.mount_token,
        )
    )
    token = _create_token_volume_dict(pod, build_config) if _provide_token else {}
    etc_hosts = (
        _create_etc_hosts_volume_dict(pod, build_config) if setup_network else {}
    )

    return {
        **empty_dirs,
        **config_maps,
        **secrets,
        **fuse_vol,
        **cvmfs,
        **slurm_vol,
        **token,
        **etc_hosts,
    }


def _make_container_list(
    build_config: BuildConfig,
    containers: Optional[List[V1Container]] = None,
    pod_volumes: Optional[Mapping[str, BaseVolume]] = None,
    use_fake_volumes: bool = False,
    is_init_container: bool = False,
    user_cache: Optional[str] = None,
) -> List[ContainerSpec]:
    """
    Internal. Creates a list of ContainerSpec objects, mounting the volumes defined by pod_volumes.

    :param containers: Kubernetes container objects
    :param pod_volumes: ApptainerCmdBuild volumes
    :return: a list of ContainerSpec
    """
    if containers is None:
        return []

    def _volumes_for_container(container):
        # NB: Uses pod_volumes and use_fake_volumes from outer scope
        if container.volume_mounts is None:
            return []

        if use_fake_volumes:
            return sum(
                [
                    *[
                        volumes.ScratchArea().mount(vm.mount_path)
                        for vm in getattr(container, "volume_mounts")
                    ],
                ],
                [],
            )

        cache_volume = (
            volumes.make_empty_dir(build_config)
            if user_cache is None
            else volumes.BaseVolume(
                init_script="mkdir %(host_path)s",
                host_path_override=user_cache,
                **build_config.base_volume_config(),
            )
        )

        return sum(
            [
                *[
                    pod_volumes.get(vm.name, volumes.ScratchArea()).mount(
                        vm.mount_path,
                        sub_path=vm.sub_path,
                        read_only=vm.read_only if vm.read_only is not None else False,
                    )
                    for vm in getattr(container, "volume_mounts")
                ],
                *[
                    pod_volumes[k].mount("/etc", read_only=True)
                    for k in pod_volumes.keys()
                    if k == "etc-hosts"
                ],
                cache_volume.mount(mount_path="/cache", read_only=False),
                *[
                    pod_volumes[k].mount(v.host_path_override)
                    for k, v in pod_volumes.items()
                    if k.startswith("slurm_vol_")
                    and v.host_path_override in build_config.volumes.slurm_paths
                ],
            ],
            [],
        )

    prefix = "init-" if is_init_container else "run-"
    return [
        ContainerSpec(
            uid=prefix + c.name,
            entrypoint=c.command[0]
            if c.command is not None and len(c.command)
            else None,
            args=(c.command[1:] if c.command and len(c.command) else [])
            + (c.args if c.args is not None else []),
            image=c.image,
            volume_binds=_volumes_for_container(c),
            # mount_termination_log=(len(containers) > 1),
            environment={
                env.name: env.value for env in (c.env or []) if env.value is not None
            },
            **build_config.container_spec_config(),
        )
        for c in containers
    ]


def _clean_keys_of_none_values(dictionary):
    """
    Service function to remove all keys corresponding to None values.
    """
    keys_to_drop = []
    for key, value in dictionary.items():
        if value is None:
            keys_to_drop.append(key)
        if isinstance(value, dict):
            _clean_keys_of_none_values(value)
        if isinstance(value, list):
            for entry in value:
                if isinstance(entry, dict):
                    _clean_keys_of_none_values(entry)

    for key in keys_to_drop:
        del dictionary[key]


def _make_network_config(
    setup_network: bool,
    build_config: BuildConfig,
    annotations: Mapping[str, str],
) -> NetworkConfig:
    if not setup_network or not build_config.network.allowed:
        return NetworkConfig(enabled=False)

    # Load the template from file
    with open(os.path.join(os.path.dirname(__file__), "network.sh")) as template_file:
        net_init_template = template_file.read()

    # Initialize the connection
    connection = annotations.get("interlink.eu/wstunnel-client-commands")
    if connection is None or connection in ["", " ", False]:
        return NetworkConfig(enabled=False)

    # Initialize the configuration based on the target site
    net_build_cfg = build_config.network.model_dump()
    volume_build_cfg = build_config.network.model_dump()

    # Update information on the cluster network from either the pod or the plugin
    net_build_cfg["cluster_resolv_conf"] = annotations.get(
        "interlink.eu/resolv-conf", open("/etc/resolv.conf").read()
    )
    if "interlink.eu/cluster-cidr" not in annotations:
        logging.getLogger("from_kubernetes").warning(
            "Annotation interlink.eu/resolv-conf not set. "
            f"Assuming the same as for the plugin api server."
        )

    net_build_cfg["cluster_cidr"] = annotations.get(
        "interlink.eu/cluster-cidr", "10.42.0.0/15"
    )

    if "interlink.eu/cluster-cidr" not in annotations:
        logging.getLogger("from_kubernetes").warning(
            "Annotation interlink.eu/cluster-cidr not set. "
            f"Assuming {net_build_cfg['cluster_cidr']}."
        )

    # Plugs the built configuration in the NetworkConfig structure
    return NetworkConfig(
        initialization=net_init_template % (net_build_cfg | volume_build_cfg),
        connection=connection,
        proxy_cmd=build_config.network.proxy_cmd,
        finalization=build_config.network.tunnel_finalization,
    )


def from_kubernetes(
    pod_raw: Dict[str, Any],
    containers_raw: Optional[List[Dict[str, Any]]] = None,
    use_fake_volumes: bool = False,
    build_config: BuildConfig = None,
    setup_network: bool = True,
) -> ApptainerCmdBuilder:
    """
    :param pod_raw:
        the definition of the pod as a raw Python dictionary

    :param containers_raw:
        the list of containers as packed by InterLink, a list of one dictionary per container with
        keys for the container name, the empty dirs, the configmaps and the secrets. Dictionary values are
        the volume definition (and not the volume sources).
        Example:
        ```yaml
        raw_containers:
          - name: main
          - emptyDirs: 123
          - configMaps:
              - metadata:
                  name: my-cfg
                data:
                  file: |
                    hello world
          - secrets:
              - metadata:
                  name: my-scrt
                stringData:
                  another_file: |
                    hello world
        ```

    :param use_fake_volumes:
        replace all volumes with scratch area, this is mainly used to enable recreating the container structure
        for asynchronous processing of the return code and log that may happen after volumes have been cleaned up.

    :param build_config:
        defines options to perform the script building

    :return:
        An instance of ApptainerCmdBuilder representing the pod
    """
    if "kind" in pod_raw.keys() and "apiVersion" in pod_raw.keys():
        if pod_raw["kind"] != "Pod" and pod_raw["apiVersion"] != "v1":
            raise ValueError("Invalid pod description")

    _clean_keys_of_none_values(pod_raw)

    if build_config is None:
        build_config = BuildConfig()

    pod = deserialize_kubernetes(pod_raw, "V1Pod")
    pod_volumes = _make_pod_volume_struct(
        pod,
        containers_raw if containers_raw is not None else [],
        setup_network,
        build_config,
    )

    # Special paths
    scratch_area = os.path.join(
        build_config.volumes.scratch_area, f".interlink.{pod.metadata.uid}"
    )
    user_cache = (
        os.path.join(
            build_config.volumes.apptainer_cachedir, pod.metadata.labels["user"]
        )
        if pod.metadata.labels is not None and "user" in pod.metadata.labels.keys()
        else None
    )

    return ApptainerCmdBuilder(
        uid=pod.metadata.name,
        init_containers=_make_container_list(
            build_config=build_config,
            containers=pod.spec.init_containers,
            pod_volumes=pod_volumes,
            use_fake_volumes=use_fake_volumes,
            is_init_container=True,
            user_cache=user_cache,
        ),
        containers=_make_container_list(
            build_config=build_config,
            containers=pod.spec.containers,
            pod_volumes=pod_volumes,
            use_fake_volumes=use_fake_volumes,
            is_init_container=False,
            user_cache=user_cache,
        ),
        scratch_area=scratch_area,
        additional_directories_in_path=build_config.volumes.additional_directories_in_path,
        cachedir=build_config.volumes.apptainer_cachedir,
        network_config=_make_network_config(
            setup_network=setup_network,
            build_config=build_config,
            annotations=pod.metadata.annotations,
        ),
    )
