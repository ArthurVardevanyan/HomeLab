#!/bin/sh

mkdir -p /tmp/.config/rclone
cp /mnt/s3/rclone.conf /tmp/.config/rclone/rclone.conf
rclone --progress sync ceph:quay-2206daee-64c6-4ec4-bed0-7413dc7f83e7 unas:quay --ignore-existing
