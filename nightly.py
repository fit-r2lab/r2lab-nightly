#!/usr/bin/env python3

"""
Rewritten nightly script.

Features:

(*) designed to be run on an hourly basis, at typically nn:19
    will check for a lease being currently held by nightly slice; returns if not
(*) defaults to all nodes but can exclude some hand-picked ones on the command-line
(*) marks failing nodes as unavailable in r2labapi, with the reason why
    (the monitor then shows it in the sidecar and the web interface)
(*) sends status mail

Performed checks on all nodes:

(*) turn node on - check it answers ping
(*) turn node off - check it does not answer ping
(*) uses 2 reference images (typically fedora and ubuntu)
(*) uploads first one, check for running image
(*) uploads second one, check for running image

"""

# pylint: disable=c0111, r0201

import sys
import os
import signal
import subprocess
import time
from enum import IntEnum
from argparse import ArgumentParser
import logging

import asyncio

from asyncssh import set_log_level

from asynciojobs import Scheduler, Job, set_debug as set_asynciojobs_debug
from apssh import SshNode, SshJob, load_private_keys

from rhubarbe.config import Config
from rhubarbe.imagesrepo import ImagesRepo
from rhubarbe.display import Display

from rhubarbe.node import Node
from rhubarbe.r2labapiproxy import R2labApiProxy
from rhubarbe.selector import (
    add_selector_arguments, selected_selector, MisformedRange)
from rhubarbe.imageloader import ImageLoader
from rhubarbe.ssh import SshProxy as SshWaiter
from rhubarbe.logger import monitor_logger

from nightmail import complete_html, send_email
from decisions import is_mass_failure


# global - need to be configurable ?
NIGHTLY_SLICE = "r2lab-nightly"
EMAIL_FROM = "nightly@faraday.inria.fr"
EMAIL_TO = ["fit-r2lab-dev@inria.fr"]

# each image is defined by a tuple
#  0: image name (for rload)
#  1: strings to expect in /etc/rhubarbe-image (any of these means it's OK)
IMAGES_TO_CHECK = [
    ("ubuntu-26", ["ubuntu-26", "u26"]),
    ("fedora-44", ["fedora-44", "f44"]),
    # ("centos-8-ssh", ["CentOS"]),
]

# power-cycle robustness: some nodes come back ON 5 to 10 seconds
# after they were sent OFF, so check OFF after OFF_CHECK_DELAY seconds,
# and do the off/on sequence OFF_ON_ROUNDS times
OFF_CHECK_DELAY = 10.
OFF_ON_ROUNDS = 3

# once the last image has been checked, keep the nodes running a bit longer,
# so that monitornodes has time to notice the final OS (metal) on each node
# before they are turned off
KEEP_RUNNING_DELAY = 5.


# reasons for failure
class Reason(IntEnum):
    WONT_TURN_ON = 1
    WONT_TURN_OFF = 2
    WONT_RESET = 3
    WONT_SSH = 4
    CANT_CHECK_IMAGE = 5
    DID_NOT_LOAD = 6

    def describe(self):
        "a stable text, as it ends up in the history of the node in r2labapi"
        return {
            Reason.WONT_TURN_ON: "won't turn on",
            Reason.WONT_TURN_OFF: "won't turn off",
            Reason.WONT_RESET: "won't reset",
            Reason.WONT_SSH: "ssh is not reachable",
            Reason.CANT_CHECK_IMAGE: "cannot check the image",
            Reason.DID_NOT_LOAD: "image did not load",
        }[self]

    def mail_column(self):
        # the outgoing mail comes with 3 columns
        # return 0 1 or 2 depending on the outgoing column
        return (0 if self.value <= 3                   # pylint: disable=w0143
                else 1 if self.value <= 5              # pylint: disable=w0143
                else 2)

# not sure how progressbar would behave in unattended mode
# that would meand no terminal and so no width to display a progressbar..


class NoProgressBarDisplay(Display):
    def dispatch_ip_percent_hook(self, *_ignore):
        print('.', end='', flush=True)

    def dispatch_ip_tick_hook(self, *_ignore):
        print('.', end='', flush=True)


cached_keys = None

# hacky; buggy apssh creates verbose session{start/end} messages
def silent_sshnode(rhubarbe_node, verbose):
    global cached_keys
    if cached_keys is None:
        # load keys only once
        cached_keys = load_private_keys()
    ssh_node = SshNode(hostname=rhubarbe_node.control_hostname(),
                       keys=cached_keys)
    ssh_node.formatter.verbose = verbose
    return ssh_node


class ProcedureSuspect(Exception):
    """
    raised when so many nodes fail a stage at once that the procedure
    itself is the prime suspect; nobody gets marked in that case
    """
    def __init__(self, stage, hostnames):
        super().__init__(f"{len(hostnames)} nodes failed stage {stage}")
        self.stage = stage
        self.hostnames = hostnames


class Nightly:                                         # pylint: disable=r0902

    def __init__(self, selector, *, verbose, dry_run, speedy):
        # work selector; will remove nodes as they fail
        self.selector = selector
        self.verbose = verbose
        self.dry_run = dry_run
        self.speedy = speedy
        #
        # keep a backup of initial scope for proper cleanup
        self.all_names = list(selector.node_names())
        # the list of failed nodes together with the reason why
        self.failures = {}
        #
        # from rhubarbe config, retrieve bandwidth and other details
        config = Config()
        self.bandwidth = int(config.value('networking', 'bandwidth'))
        self.backoff = int(config.value('networking', 'ssh_backoff'))
        self.load_timeout = float(config.value('nodes', 'load_nightly_timeout'))
        self.wait_timeout = float(config.value('nodes', 'wait_nightly_timeout'))
        self.ssh_timeout = float(config.value('nodes', 'ssh_nightly_timeout'))
        # explicitly call init_nodes() each time a scheduler is created
        # any substraction (failing node) is done in mark_and_exclude()
        # which acts directly on the selector
        self.init_nodes()
        if verbose:
            monitor_logger.setLevel(logging.DEBUG)
        else:
            monitor_logger.setLevel(logging.INFO)


    def init_nodes(self):
        """
        we need to redo this several times
        because self.bus is attached to an asyncio loop
        """
        #
        # accessories
        self.bus = asyncio.Queue()
        self.nodes = {Node(x, self.bus) for x in self.selector.cmc_names()}
        self.display = NoProgressBarDisplay(self.nodes, self.bus)


    def print(self, *args):
        message = " ".join(str(x) for x in args)
        self.display.dispatch(message)

    def verbose_msg(self, *args):
        if self.verbose:
            self.print("verbose:", *args)


    def mark_and_exclude(self, node, reason, message=None):
        """
        what to do when a node is found as being non-nominal
        (*) remove it from further actions
        (*) mark it as unavailable
        (*) remember the reason why for producing summary
        """
        self.selector.add_or_delete(node.id, add_if_true=False)
        self.failures[node.id] = reason
        self.print(f"marking node {node.id} as unavailable for reason {reason}"
                   f" {message or ''}")
        self.mark_unavailable(node, reason)

    def mark_unavailable(self, node, reason):
        """
        record in r2labapi that the node is not available; this needs
        the admin_token in the [r2labapi] section of the rhubarbe config;
        a node that is already marked is left alone, so as not to overwrite
        a reason that somebody wrote, nor to fill the history every hour
        """
        if self.dry_run:
            self.print(f"dry_run mode: node {node.id} not marked as"
                       f" unavailable ({reason.describe()})")
            return
        try:
            config = Config()
            proxy = R2labApiProxy(
                config.value('r2labapi', 'url'),
                config.value('r2labapi', 'admin_token'),
                timeout=10)
            current = proxy.get_node_availability(node.id)
            if current['status'] == 'ko':
                self.print(f"node {node.id} was already marked unavailable"
                           f" ({current.get('reason') or 'no reason'})")
                return
            proxy.set_node_availability(
                node.id, 'ko', f"nightly: {reason.describe()}")
        except Exception as exc:
            self.print(f"r2labapi update failed for node {node.id}: {exc}")


    def report_failures(self, stage, candidates, total):
        """
        candidates is a list of (node, reason, message) for nodes that
        failed this stage, among total nodes that went through it;
        either blame the nodes individually, or - if there are far too many -
        raise ProcedureSuspect without marking anybody in r2labapi
        """
        if is_mass_failure(len(candidates), total):
            names = sorted(node.control_hostname() for node, _, _ in candidates)
            self.print(f"SUSPECT PROCEDURE: {len(candidates)}/{total} nodes"
                       f" failed stage {stage} - NOT marking any node:"
                       f" {' '.join(names)}")
            raise ProcedureSuspect(stage, names)
        for node, reason, message in candidates:
            self.mark_and_exclude(node, reason, message)


    def global_send_action(self, mode, delay=5.):
        self.verbose_msg(f"delay={delay}")
        # nodes that already failed in a previous round are left alone
        nodes = [node for node in self.nodes
                 if node.id not in self.failures]
        actions = (node.send_action(message=mode, check=True, check_delay=delay)
                   for node in nodes)
        async def gather_with_timeout(*actions, timeout):
            return await asyncio.wait_for(
                asyncio.gather(*actions),
                timeout=timeout
            )
        with asyncio.Runner() as runner:
            # somewhat arbitrary, but use wait_timeout
            runner.run(
                gather_with_timeout(
                    *actions, timeout=self.wait_timeout))
        reason = (
            Reason.WONT_TURN_ON if mode == 'on'
            else Reason.WONT_TURN_OFF if mode == 'off'
            else Reason.WONT_RESET)
        for node in nodes:
            if node.action:
                self.print(f"{node.control_hostname()}: {mode} OK")
            else:
                self.mark_and_exclude(
                    node, reason, f"can't send action {mode} - delay was {delay}")


    def global_load_image(self, image_name):

        # locate image
        the_imagesrepo = ImagesRepo()
        actual_image = the_imagesrepo.locate_image(
            image_name, look_in_global=True)
        if not actual_image:
            self.print(f"image file {image_name} not found - emergency exit")
            exit(1)

        # load image
        self.verbose_msg(f"image={actual_image}")
        self.verbose_msg(f"bandwidth={self.bandwidth}")
        self.verbose_msg(f"timeout={self.load_timeout}")
        self.init_nodes()
        loader = ImageLoader(self.nodes, image=actual_image,
                             bandwidth=self.bandwidth,
                             message_bus=self.bus,
                             display=self.display)
        self.print(f"loading image {actual_image}"
                   f" (timeout = {self.load_timeout})")
        retcod = loader.main(reset=True, timeout=self.load_timeout)
        if retcod == 0:
            self.print("load done")
        else:
            # timeout, or at least one node failed - we cannot tell which
            # here, so the nodes will be checked individually afterwards
            self.print(f"load FAILED (retcod={retcod}) - timeout or at least"
                       f" one node did not get the image")


    def global_wait_ssh(self):
        # wait for nodes to be ssh-reachable
        self.print(f"waiting for {len(self.nodes)} nodes"
                   f" (timeout={self.wait_timeout})")
        self.init_nodes()
        sshs = [SshWaiter(node, verbose=self.verbose) for node in self.nodes]
        jobs = [Job(ssh.wait_for(self.backoff, timeout=self.ssh_timeout), critical=False)
                for ssh in sshs]

        scheduler = Scheduler(Job(self.display.run(), forever=True),
                              *jobs,
                              critical=False,
                              timeout=self.wait_timeout)
        if not scheduler.run():
            self.verbose and scheduler.debrief()        # pylint: disable=w0106
        # exclude nodes that have not behaved
        # SshWaiter.wait_for retries forever and never raises, so a node
        # that could not be reached shows up as a job that is not done
        candidates = []
        for node, job in zip(self.nodes, jobs):
            exc = job.raised_exception()
            self.verbose_msg(
                f"node {node.id} wait_ssh_job -> done={job.is_done()}",
                f"exc={exc}")
            if exc or not job.is_done():
                message = (f"OOPS {type(exc)} {exc}" if exc
                           else "ssh not reachable before timeout")
                candidates.append((node, Reason.WONT_SSH, message))
        self.report_failures("wait_ssh", candidates, len(self.nodes))


    def global_check_image(self, _image, check_strings):
        # on the remaining nodes: check image marker
        self.init_nodes()
        self.print(f"checking {len(self.nodes)} nodes"
                   f" against {check_strings} in /etc/rhubarbe-image")

        grep_pattern = "|".join(check_strings)
        check_command = (
            f"tail -1 /etc/rhubarbe-image | grep -q -E '{grep_pattern}'")
        jobs = [
            SshJob(node=silent_sshnode(node, verbose=self.verbose),
                   command=check_command,
                   critical=False)
            for node in self.nodes
        ]

        scheduler = Scheduler(Job(self.display.run(), forever=True),
                              *jobs,
                              critical=False,
                              timeout=self.wait_timeout)
        if not scheduler.run():
            self.verbose and scheduler.debrief()        # pylint: disable=w0106
        # exclude nodes that have not behaved
        candidates = []
        for node, job in zip(self.nodes, jobs):
            if not job.is_done() or job.raised_exception():
                self.verbose_msg(
                    f"checking {grep_pattern}: something went badly wrong with {node}")
                message = None
                if exc := job.raised_exception():
                    message = f"OOPS {type(exc)} {exc}"
                candidates.append((node, Reason.CANT_CHECK_IMAGE, message))
                continue
            if not job.result() == 0:
                explanation = f"wrong image found on {node} - looking for {grep_pattern}"
                self.verbose_msg(explanation)
                candidates.append((node, Reason.DID_NOT_LOAD, explanation))
                continue
            self.print(f"node {node} checked out OK" )
        self.report_failures("check_image", candidates, len(self.nodes))


    def abort_suspect(self, image, suspect):
        """
        too many nodes failed at once: send a mail that says so
        (nobody has been marked), and turn everything off
        """
        subject = (f"R2lab nightly : PROCEDURE SUSPECT -"
                   f" {len(suspect.hostnames)} nodes failed {suspect.stage}"
                   f" on {image} - no node marked")
        html = (f"<p>{suspect.stage} failed on {len(suspect.hostnames)}"
                f" nodes while loading <b>{image}</b>: this is more likely a"
                f" problem with the procedure (global timeout, a node that"
                f" stalls the load, network...) than with the nodes, so"
                f" <b>no node was marked unavailable</b>.</p>"
                f"<p>nodes concerned: {' '.join(suspect.hostnames)}</p>"
                f"<p>see the journal of r2lab-nightly.service</p>")
        self.print("sending summary mail (procedure suspect)")
        if self.dry_run:
            send_email(EMAIL_FROM, ['thierry.parmentelat@inria.fr'], subject, html)
        else:
            send_email(EMAIL_FROM, EMAIL_TO, subject, html)
        self.print("turning off")
        self.all_off()
        self.print("turned off - bye")
        signal.alarm(0)
        return False


    def current_owner(self):
        """
        return:
        * None if nobody currently has a lease
        * True if we currently have the lease
        * False if somebody else currently has the lease
        """
        config = Config()
        api_url = config.value('r2labapi', 'url')
        proxy = R2labApiProxy(api_url)
        current = proxy.get_current_leases()
        if not current:
            return None
        for lease in current:
            if lease.get('slice_name') == NIGHTLY_SLICE:
                return True
        return False


    def all_off(self):
        if self.dry_run:
            self.print("dry_run mode: skip all-off")
            return
        command = "rhubarbe bye --nodes --phones --pdus"
        for host in self.all_names:
            command += f" {host}"
        # command += "> /var/log/all-off.log"
        try:
            subprocess.run(command, shell=True, timeout=300)
        except subprocess.TimeoutExpired:
            self.print("all_off: timed out after 300s — moving on")


    def run(self):
        """
        does everything and returns True if all nodes are fine
        """

        def _alarm_handler(signum, frame):
            raise SystemExit("nightly: SIGALRM hard timeout — forcing exit")
        signal.signal(signal.SIGALRM, _alarm_handler)
        signal.alarm(3600)

        # we have the lease, let's get down to business
        # skip this test in dry_run mode
        self.print(40*'=')
        showtime = time.strftime("%Y-%m-%d@%H:%M:%S", time.localtime(time.time()))
        self.print(f"Nightly check - starting at {showtime}")

        self.print(40*'=')

        self.verbose_msg(f"focus is {self.all_names}")

        number_nodes = len(self.all_names)

        current_owner = self.current_owner()
        self.verbose_msg(f"current_owner={current_owner}")

        # somebody else
        if current_owner is False:
            self.verbose_msg("somebody else owns the testbed - silently exit")
            exit(0)
        # nobody at all : make sure the testbed is switched off
        elif current_owner is None:
            self.all_off()
            self.verbose_msg("no lease set - turning off")
            return True

        if not self.dry_run:
            self.global_send_action('on')
            self.global_send_action('reset')
            # a misbehaving node typically comes back on 5 to 10 seconds
            # after it pretended to turn off; so wait OFF_CHECK_DELAY
            # before checking, and repeat the off/on sequence a few times
            # to make the detection more robust
            # (the sequence ends with off, as it used to)
            for round_number in range(1, OFF_ON_ROUNDS + 1):
                self.print(f"off/on round {round_number}/{OFF_ON_ROUNDS}")
                self.global_send_action('off', delay=OFF_CHECK_DELAY)
                if round_number < OFF_ON_ROUNDS:
                    self.global_send_action('on')
        else:
            print("nightly in dry_run mode just does ON - off and reset are skipped")
            self.global_send_action('on')


        images_expected = (
            IMAGES_TO_CHECK
            if not self.speedy
            else IMAGES_TO_CHECK[:1])

        try:
            for image, check_strings in images_expected:
                if not self.dry_run:
                    self.global_load_image(image)
                else:
                    print("nightly in dry_run mode won't load any image on node")
                self.global_wait_ssh()
                self.global_check_image(image, check_strings)
        except ProcedureSuspect as suspect:
            return self.abort_suspect(image, suspect)

        if not self.dry_run:
            self.print(f"keeping nodes up for {KEEP_RUNNING_DELAY}s "
                       f"before turning off")
            time.sleep(KEEP_RUNNING_DELAY)

        self.print("sending summary mail")
        html = complete_html(self.all_names, self.failures)
        if self.failures:
            subject = (f"R2lab nightly : {len(self.failures)} issue(s)"
                       f" on {number_nodes} node(s)")
        else:
            subject = (f"R2lab nightly : all is fine"
                       f" on {number_nodes} node(s)")

        if self.dry_run:
            print("dry_run mode: sending just one mail")
            send_email(EMAIL_FROM, ['thierry.parmentelat@inria.fr'], subject, html)
        else:
            send_email(EMAIL_FROM, EMAIL_TO, subject, html)

        self.print("turning off")
        self.all_off()
        self.print("turned off - bye")

        signal.alarm(0)
        # True means everything is OK
        return True


####################
USAGE = """
Run nightly check procedure on R2lab
"""


def main():
    parser = ArgumentParser(usage=USAGE)
    parser.add_argument("-v", "--verbose", action='store_true', default=False,
                        help="more verbose output")
    parser.add_argument("-n", "--dry-run", action='store_true', default=False,
                        help="DEBUG ONLY: minimal interactions with node,"
                        " that are expected to be ON;"
                        "won't check on and off and reset; "
                        "won't load any image on node")
    parser.add_argument("-s", "--speedy", action='store_true', default=False,
                        help="DEBUG ONLY: will only load one image")
    add_selector_arguments(parser)

    args = parser.parse_args()

    selector = selected_selector(args, defaults_to_all=True)
    nightly = Nightly(selector,
                      dry_run=args.dry_run, verbose=args.verbose, speedy=args.speedy)

    # turn off asyncssh info message unless verbose
    if not args.verbose:
        set_log_level(logging.ERROR)
    # temporary?
    set_asynciojobs_debug(True)

    return 0 if nightly.run() else 1


if __name__ == '__main__':
    try:
        exit(main())
    except MisformedRange as exc:
        print("ERROR: ", exc)
        exit(1)
