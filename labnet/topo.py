#!/usr/bin/env python3
"""sudo python3 labnet/topo.py : isolated Mininet lab, no external NAT.
Each client host has one IP, so 'lab' behaves like a NAT group at the server."""
from mininet.net import Mininet
from mininet.link import TCLink
from mininet.node import OVSBridge
from mininet.cli import CLI

net = Mininet(switch=OVSBridge, controller=None, link=TCLink)
s1, s2 = net.addSwitch("s1"), net.addSwitch("s2")
server = net.addHost("server", ip="10.0.0.1/24")
net.addLink(server, s2)
net.addLink(s1, s2, bw=100, delay="1ms")  # campus uplink (assumed values)
for name, n, opts in (
        ("lab", 2, dict(bw=100, delay="2ms")),
        ("hostel", 3, dict(bw=10, delay="15ms", loss=0.1)),
        ("mobile", 4, dict(bw=2, delay="60ms", jitter="20ms", loss=2)),
        ("attacker", 9, dict(bw=100, delay="2ms"))):
    net.addLink(net.addHost(name, ip=f"10.0.0.{n}/24"), s1, **opts)
net.start()
try:
    CLI(net)
finally:
    net.stop()
