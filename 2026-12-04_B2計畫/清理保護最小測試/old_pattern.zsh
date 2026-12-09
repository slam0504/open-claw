#!/bin/zsh
# 重現原計畫第 72 行的寫法
WORK=$1
cleanup() { print cleanup >> $WORK/effects.log }
trap cleanup EXIT INT TERM
print ready > $WORK/marker
for i in {1..30}; do sleep 0.1; done
print after >> $WORK/marker
