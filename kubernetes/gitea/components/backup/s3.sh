#!/bin/sh

mkdir -p /tmp/.config/rclone
cp /mnt/s3/rclone.conf /tmp/.config/rclone/rclone.conf
rclone --progress sync ceph:gitea-64cf49f6-df6e-4146-aed8-eb0283f8ea64 unas:gitea --ignore-existing
