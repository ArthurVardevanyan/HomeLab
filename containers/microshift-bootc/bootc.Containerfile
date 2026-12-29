# syntax=docker/dockerfile-1
# MicroShift BootC Containerfile
#
# Builds a MicroShift BootC image with:
# - All OS-level configs baked in (firewall, sysctl, cockpit)
# - MicroShift enabled as a host systemd service (bootc boots via systemd)
# - UFS kernel modules + initramfs for MinisForum S100
# - Optional Cockpit installation
#
# Build Args:
#   COCKPIT       Enable Cockpit installation (default: 0)
#   DOMAIN        Domain for API server (default: microshift.dc2.vardevanyan.com)
#   BUILD_MODE    RPM source mode: local or release (default: release)
# ==============================================================================

# Builder base is a generic orchestration shell only: in release mode (CI
# default) it just downloads pre-built RPMs, and in local mode the actual
# RPM build runs in upstream's own nested container (packaging/rpm.Containerfile,
# pinned to quay.io/centos/centos:stream9 upstream), so nothing here depends on
# stream9. Keep it aligned with the stream10 final image below.
FROM quay.io/centos/centos:stream10-minimal AS builder

ARG BUILD_MODE=release
ARG GH_TOKEN=""
ARG USHIFT_GITREF=main

ENV \
  BUILD_MODE=${BUILD_MODE} \
  GH_TOKEN=${GH_TOKEN} \
  CLONE_DIR=/tmp/microshift-build \
  ASSETS_TMP_DIR=/tmp/microshift-assets \
  LVM_DISK=/var/lib/microshift-okd/lvmdisk.image \
  LVM_VOLSIZE=75G \
  VG_NAME=myvg1 \
  EXTRA_CONFIG=/etc/microshift/config.d/10-san.yaml \
  DOMAIN=microshift.dc2.vardevanyan.com \
  API_SERVER_PORT=6443 \
  KUBECONFIG=/var/lib/microshift/resources/kubeadmin/kubeconfig \
  LAST_IMAGE_FILE=/var/lib/microshift-okd/.last_image \
  COCKPIT=0 \
  USHIFT_GIT_URL=https://github.com/microshift-io/microshift.git \
  OKD_VERSION_TAG=unknown \
  OKD_RELEASE_IMAGE_X86_64="quay.io/okd/scos-release" \
  OKD_RELEASE_IMAGE_AARCH64="ghcr.io/microshift-io/okd/okd-release-arm64" \
  BOOTC_IMAGE_URL=quay.io/centos-bootc/centos-bootc \
  PUSH_REGISTRY=registry.arthurvardevanyan.com \
  PUSH_ORG=homelab \
  WITH_KINDNET=1 \
  WITH_TOPOLVM=1 \
  WITH_OLM=1 \
  WITH_MULTUS=1 \
  EMBED_CONTAINER_IMAGES=0 \
  EMBED_TEST_IMAGE=1

# Install build dependencies
RUN microdnf -y install git tar make gcc go sudo shadow-utils findutils curl && \
  microdnf -y install dnf && \
  microdnf clean all

# Clone upstream repos
RUN mkdir -p "$CLONE_DIR" "$ASSETS_TMP_DIR" && \
  git clone --branch "$USHIFT_GITREF" --single-branch "$USHIFT_GIT_URL" "$CLONE_DIR" && \
  git clone --depth 1 --branch main https://github.com/openshift/microshift.git "$ASSETS_TMP_DIR" && \
  mkdir -p "$CLONE_DIR/assets/release" "$CLONE_DIR/packaging/crio.conf.d" && \
  cp "$ASSETS_TMP_DIR/assets/release/"* "$CLONE_DIR/assets/release/" && \
  cp "$ASSETS_TMP_DIR/packaging/crio.conf.d/"* "$CLONE_DIR/packaging/crio.conf.d/" && \
  rm -rf "$ASSETS_TMP_DIR"

# Download/copy RPMs based on BUILD_MODE (do NOT call upstream Makefile's image target)
RUN if [ "$BUILD_MODE" = "local" ]; then \
      echo "Building RPMs from source (BUILD_MODE=local)..."; \
      USHIFT_GITREF="$USHIFT_GITREF" \
      OKD_VERSION_TAG="$OKD_VERSION_TAG" \
      OKD_RELEASE_IMAGE_X86_64="$OKD_RELEASE_IMAGE_X86_64" \
      OKD_RELEASE_IMAGE_AARCH64="$OKD_RELEASE_IMAGE_AARCH64" \
      BOOTC_IMAGE_URL="$BOOTC_IMAGE_URL" \
      BOOTC_IMAGE_TAG="$BOOTC_IMAGE_TAG" \
      WITH_KINDNET="$WITH_KINDNET" \
      WITH_TOPOLVM="$WITH_TOPOLVM" \
      WITH_OLM="$WITH_OLM" \
      WITH_MULTUS="$WITH_MULTUS" \
      EMBED_CONTAINER_IMAGES="$EMBED_CONTAINER_IMAGES" \
      EMBED_TEST_IMAGE="$EMBED_TEST_IMAGE" \
      make -f "$CLONE_DIR/Makefile" rpm; \
    elif [ "$BUILD_MODE" = "release" ]; then \
      echo "Downloading pre-built RPMs from GitHub releases..."; \
      mkdir -p "$CLONE_DIR/_output/rpmbuild/RPMS/" && \
      TEMP_DIR=$(mktemp -d) && \
      curl -fsSL --retry 3 -L "https://github.com/microshift-io/microshift/releases/latest/download/microshift-rpms-$(uname -m).tgz" -o "$TEMP_DIR/rpms.tgz" && \
      tar -xzf "$TEMP_DIR/rpms.tgz" -C "$TEMP_DIR/" && \
      find "$TEMP_DIR" -name "*.rpm" -exec mv {} "$CLONE_DIR/_output/rpmbuild/RPMS/" \; && \
      VERSION=$(curl -fsSL --max-time 10 "https://api.github.com/repos/microshift-io/microshift/releases/latest" | grep '"tag_name"' | head -1 | awk -F'"' '{print $$4}') && \
      if [ -n "$VERSION" ]; then \
        echo "$VERSION" > "$CLONE_DIR/_output/rpmbuild/RPMS/version.txt"; \
      else \
        echo "unknown" > "$CLONE_DIR/_output/rpmbuild/RPMS/version.txt"; \
      fi && \
      rm -rf "$TEMP_DIR"; \
    elif [ "$BUILD_MODE" = "copr" ]; then \
      echo "ERROR: BUILD_MODE=copr is not supported. Use BUILD_MODE=release instead."; \
      exit 1; \
    fi; \
    echo "RPMs are ready in $CLONE_DIR/_output/rpmbuild/RPMS/"

# ==============================================================================
# Final image
# ==============================================================================
FROM quay.io/centos-bootc/centos-bootc:stream10 AS os-base

# Update the OS (and therefore the kernel) once, here, so the UFS modules built
# in the next stage always match the kernel that ships in the final image.
RUN dnf -y update && dnf clean all && rm -rf /var/cache/*

# ==============================================================================
# UFS modules (MinisForum S100). The CentOS Stream 10 kernel ships without
# CONFIG_SCSI_UFSHCD, so build ufshcd-{core,pci,pltfrm} against its exact version.
# Set WITH_UFS=0 to skip.
# ==============================================================================
FROM os-base AS ufs-builder
ARG WITH_UFS=1
ENV WITH_UFS=${WITH_UFS}
COPY build-ufs-modules.sh /usr/local/bin/build-ufs-modules.sh
RUN /usr/local/bin/build-ufs-modules.sh

# ==============================================================================
# Final image
# ==============================================================================
FROM os-base

LABEL org.opencontainers.image.source="https://github.com/ArthurVardevanyan/HomeLab" \
  org.opencontainers.image.title="MicroShift BootC" \
  org.opencontainers.image.description="MicroShift BootC image with baked-in OS configs and MicroShift enabled as a systemd service" \
  org.opencontainers.image.licenses="Apache-2.0"

ARG DOMAIN=microshift.dc2.vardevanyan.com
ARG COCKPIT=0
ARG NODE_IP=10.102.1.7
ARG WITH_KINDNET=1
ARG WITH_TOPOLVM=1
ARG WITH_OLM=1
ARG WITH_MULTUS=1

ENV \
  CONTAINER_NAME=microshift-okd \
  LVM_DISK=/var/lib/microshift-okd/lvmdisk.image \
  LVM_VOLSIZE=75G \
  VG_NAME=myvg1 \
  EXTRA_CONFIG=/etc/microshift/config.d/10-san.yaml \
  DOMAIN=${DOMAIN} \
  NODE_IP=${NODE_IP} \
  API_SERVER_PORT=6443 \
  KUBECONFIG=/var/lib/microshift/resources/kubeadmin/kubeconfig \
  LAST_IMAGE_FILE=/var/lib/microshift-okd/.last_image \
  COCKPIT=${COCKPIT} \
  WITH_KINDNET=${WITH_KINDNET} \
  WITH_TOPOLVM=${WITH_TOPOLVM} \
  WITH_OLM=${WITH_OLM} \
  WITH_MULTUS=${WITH_MULTUS} \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Copy scripts
COPY setup-lvm.sh /usr/local/bin/setup-lvm.sh
COPY postinstall-custom.sh /usr/local/bin/postinstall-custom.sh

# Copy SSH public keys for root SSH access (injected at build time for CI,
# or from .ssh-keys/authorized_keys generated by the Makefile for local builds)
COPY .ssh-keys/authorized_keys /root/.ssh/authorized_keys
RUN chmod 600 /root/.ssh/authorized_keys

# Copy RPMs from builder stage (do NOT use upstream create_repos.sh — it has version detection bugs)
COPY --from=builder /tmp/microshift-build/_output/rpmbuild/RPMS/ /tmp/microshift-rpms/

# Install required packages and MicroShift with dependencies
RUN \
  # Import EPEL GPG key and install EPEL repo
  rpm --import https://dl.fedoraproject.org/pub/epel/RPM-GPG-KEY-EPEL-9 && \
  rpm -Uvh https://dl.fedoraproject.org/pub/epel/epel-release-latest-9.noarch.rpm && \
  # Install createrepo_c and ca-certificates for repo creation
  dnf install -y createrepo_c ca-certificates && \
  # Create local MicroShift repo and index it
  echo "[microshift-local]" > /etc/yum.repos.d/microshift-local.repo && \
  echo "name=MicroShift Local Repository" >> /etc/yum.repos.d/microshift-local.repo && \
  echo "baseurl=file:///tmp/microshift-rpms" >> /etc/yum.repos.d/microshift-local.repo && \
  echo "enabled=1" >> /etc/yum.repos.d/microshift-local.repo && \
  echo "gpgcheck=0" >> /etc/yum.repos.d/microshift-local.repo && \
  createrepo /tmp/microshift-rpms && \
  # Detect MicroShift major.minor version from RPM filename - write to file to avoid variable issues
  for f in /tmp/microshift-rpms/microshift-[0-9]*.rpm; do basename "$f" | cut -d- -f2 | cut -d. -f1,2 > /tmp/ms-ver.txt; break; done && \
  MS_VER=$(cat /tmp/ms-ver.txt) && \
  echo "Detected MicroShift version: ${MS_VER}" && \
  # Guard: fail loudly if the glob above did not match (upstream RPM naming
  # changed) instead of letting garbage propagate into a confusing repo 404.
  echo "${MS_VER}" | grep -Eq '^[0-9]+\.[0-9]+$' || { \
    echo "ERROR: failed to detect MicroShift major.minor version from RPM names in /tmp/microshift-rpms (got '${MS_VER}')." >&2; \
    echo "Upstream RPM naming may have changed; expected e.g. microshift-<major>.<minor>_<...>.rpm" >&2; \
    exit 1; \
  } && \
  echo "[openshift-mirror-beta]" > /etc/yum.repos.d/microshift-deps.repo && \
  echo "name=OpenShift Mirror Beta Repository" >> /etc/yum.repos.d/microshift-deps.repo && \
  echo "baseurl=https://mirror.openshift.com/pub/openshift-v4/dependencies/rpms/${MS_VER}-el9-beta/" >> /etc/yum.repos.d/microshift-deps.repo && \
  echo "enabled=1" >> /etc/yum.repos.d/microshift-deps.repo && \
  echo "gpgcheck=0" >> /etc/yum.repos.d/microshift-deps.repo && \
  # Optional components. They MUST be installed in this same RUN: the local RPM repo
  # is deleted at the end of it, so a later `dnf install` cannot find them.
  # CNI stays OVN-Kubernetes (microshift-networking); WITH_KINDNET is intentionally unused.
  OPTIONAL_PKGS="" && \
  if [ "${WITH_TOPOLVM}" = "1" ]; then OPTIONAL_PKGS="${OPTIONAL_PKGS} microshift-topolvm microshift-topolvm-release-info"; fi && \
  if [ "${WITH_OLM}" = "1" ]; then OPTIONAL_PKGS="${OPTIONAL_PKGS} microshift-olm microshift-olm-release-info"; fi && \
  if [ "${WITH_MULTUS}" = "1" ]; then OPTIONAL_PKGS="${OPTIONAL_PKGS} microshift-multus microshift-multus-release-info"; fi && \
  echo "Optional MicroShift packages:${OPTIONAL_PKGS:- (none)}" && \
  # Install MicroShift and its OpenShift dependencies from the configured repos
  # shellcheck disable=SC2086
  dnf install -y \
    microshift \
    microshift-release-info \
    microshift-networking \
    cri-o \
    cri-tools \
    openshift-clients \
    openvswitch3.4 \
    ${OPTIONAL_PKGS} && \
  # Cleanup
  rm -rf /tmp/microshift-rpms && \
  rm -f /etc/yum.repos.d/microshift-local.repo /etc/yum.repos.d/microshift-deps.repo && \
  dnf clean all && rm -rf /var/cache/* && \
  rm -rf /usr/share/doc/* /usr/share/man/* /usr/share/info/*

# Make scripts executable
RUN chmod +x /usr/local/bin/setup-lvm.sh /usr/local/bin/postinstall-custom.sh

# TopoLVM: force lvmd to use a thin pool instead of the default thick
# (volume-group) device class.  Since MicroShift 5.0 the microshift-topolvm
# RPM ships the lvmd config as the host file /etc/topolvm/lvmd.yaml (upstream
# PR #257 "Enable customized lvmd config"), which the lvmd DaemonSet mounts
# via hostPath; the Helm-rendered ConfigMap (topolvm-lvmd-0) that older RPMs
# shipped is gone.  So replace the RPM's default file at build time with our
# thin-pool config instead of patching the rendered manifests.
COPY topolvm-lvmd.yaml /usr/share/microshift-bootc/
RUN if [ "${WITH_TOPOLVM}" = "1" ]; then \
      # Replace the RPM's default lvmd config with the thin-pool one and \
      # verify it landed (the lvmd DaemonSet mounts this file via hostPath). \
      install -D -m 0644 /usr/share/microshift-bootc/topolvm-lvmd.yaml \
        /etc/topolvm/lvmd.yaml && \
      grep -q 'type: thin' /etc/topolvm/lvmd.yaml; \
    fi
COPY microshift-lvm.service /usr/lib/systemd/system/microshift-lvm.service
RUN systemctl enable microshift-lvm.service

# MicroShift runs on the host as microshift.service (enabled below); this is a
# bootc image booted via systemd, so no ENTRYPOINT/CMD is set. Setting one makes
# `podman run <image> bootc install ...` run the entrypoint instead of bootc.
RUN systemctl enable microshift.service

# Set up LVM directory
RUN mkdir -p /var/lib/microshift-okd

# Set up MicroShift directories
RUN mkdir -p /var/lib/microshift/resources/kubeadmin

# Persistent hostname. Must be COPY (not a RUN write): buildah bind-mounts
# /etc/hostname, /etc/hosts and /etc/resolv.conf during RUN steps, so anything
# written there is discarded and never lands in the image layer.
COPY <<EOT /etc/hostname
${DOMAIN}
EOT

# Run post-install script to configure sysctl, CRI-O policy, SANs, DNS, etc.
# The build fails if the script is missing or its key outputs are not produced
# (a missing policy.json otherwise only shows up on the node, as CRI-O pod
# sandbox failures and a greenboot rollback).
RUN /usr/local/bin/postinstall-custom.sh && \
  test -f /etc/containers/policy.json && \
  test -d /etc/containers/registries.d && \
  test -f /etc/sysctl.d/99-microshift.conf && \
  test -f "${EXTRA_CONFIG}" && \
  rpm -q microshift-networking && \
  { [ "${WITH_TOPOLVM}" != "1" ] || { rpm -q microshift-topolvm && grep -q 'type: thin' /etc/topolvm/lvmd.yaml; }; } && \
  { [ "${WITH_OLM}" != "1" ] || rpm -q microshift-olm; } && \
  { [ "${WITH_MULTUS}" != "1" ] || rpm -q microshift-multus; } && \
  systemctl is-enabled microshift-lvm.service

# tmpfiles.d rules shipped from /usr/lib (always taken from the image, so node-side
# /etc drift cannot disable them; /root and /var are not populated on bootc upgrades):
#  - L: symlink root's kubeconfig to MicroShift's admin kubeconfig (created at runtime)
#  - C: restore CRI-O's policy.json and registries.d from /usr/share/containers if
#    missing from /etc (CRI-O el9 build only looks in /etc/containers)
RUN cat > /usr/lib/tmpfiles.d/microshift-bootc.conf <<'EOF'
L /root/.kube/config - - - - /var/lib/microshift/resources/kubeadmin/kubeconfig
C /etc/containers/policy.json - - - - /usr/share/containers/policy.json
C /etc/containers/registries.d - - - - /usr/share/containers/registries.d
EOF

# Loose reverse-path filtering so asymmetric anycast DNS traffic is not dropped.
# The anycast VIP 10.101.9.53 is announced over BGP on the br1.10 uplink, but the
# return route for most clients is br-ex (default via 10.101.1.1). Strict mode (1)
# drops that asymmetric traffic at the kernel; loose mode (2) only requires the
# source to be reachable on some interface. The effective value is
# max(all, <interface>), so setting "all" covers interfaces that
# NetworkManager/OVS recreate (br1.10, eth0). Shipped from /usr/lib (not /etc) so
# bootc upgrades always deliver the image's value instead of a stale node-side
# override. Mirrors machineConfigs/servers/microshift/etc/sysctl.d/ and
# okd/okd-configuration/components/rp-filter-loose/.
RUN cat > /usr/lib/sysctl.d/99-rp-filter-loose.conf <<'EOF'
# Loose RPF for asymmetric anycast DNS traffic; see the bootc.Containerfile
# comment above this file for the full rationale.
net.ipv4.conf.all.rp_filter = 2
EOF
RUN grep -q '^net.ipv4.conf.all.rp_filter = 2$' /usr/lib/sysctl.d/99-rp-filter-loose.conf

# Greenboot: MicroShift on first boot (image pulls, OVN, cert generation) can take
# longer than the 600s default on this hardware. A too-short timeout burns the boot
# counter and pins the node to the rollback deployment. Keep rollback enabled.
RUN sed -i -E '/^#?\s*(MICROSHIFT_WAIT_TIMEOUT_SEC|GREENBOOT_MAX_BOOT_ATTEMPTS)=/d' /etc/greenboot/greenboot.conf && \
  printf '%s\n' 'GREENBOOT_MAX_BOOT_ATTEMPTS=3' 'MICROSHIFT_WAIT_TIMEOUT_SEC=1200' >> /etc/greenboot/greenboot.conf && \
  grep -E '^(GREENBOOT_MAX_BOOT_ATTEMPTS|MICROSHIFT_WAIT_TIMEOUT_SEC)=' /etc/greenboot/greenboot.conf

# Install the out-of-tree UFS modules (MinisForum S100) and rebuild the initramfs
# so the machine can see its internal UFS disk at boot. Modules are unsigned, so
# Secure Boot must be off. No-op when WITH_UFS=0.
ARG WITH_UFS=1
COPY --from=ufs-builder /out/ /tmp/ufs-out/
RUN set -eux; \
  case "${WITH_UFS}" in 0|1) ;; *) echo "ERROR: WITH_UFS must be 0 or 1, got '${WITH_UFS}'"; exit 1;; esac; \
  if [ "${WITH_UFS}" = "1" ]; then \
    KVER=$(find /usr/lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\n'); \
    [ "$(echo "${KVER}" | wc -l)" -eq 1 ]; \
    [ "$(cat /tmp/ufs-out/kver)" = "${KVER}" ] || { echo "UFS modules were built for a different kernel than the final image"; exit 1; }; \
    mkdir -p "/usr/lib/modules/${KVER}/extra/ufs" /usr/lib/dracut/dracut.conf.d; \
    cp /tmp/ufs-out/ufs/*.ko "/usr/lib/modules/${KVER}/extra/ufs/"; \
    depmod -a "${KVER}"; \
    echo 'add_drivers+=" ufshcd-core ufshcd-pci "' > /usr/lib/dracut/dracut.conf.d/99-ufs.conf; \
    dracut -vf --no-hostonly "/usr/lib/modules/${KVER}/initramfs.img" "${KVER}"; \
    chmod 0644 "/usr/lib/modules/${KVER}/initramfs.img"; \
    lsinitrd "/usr/lib/modules/${KVER}/initramfs.img" | grep -q 'ufshcd-pci'; \
  fi; \
  rm -rf /tmp/ufs-out
