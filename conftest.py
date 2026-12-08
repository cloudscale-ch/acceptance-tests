import os
import pytest
import random
import re
import requests
import secrets

from api import API
from constants import API_URL
from constants import LOCKS_PATH
from constants import RUNNER_ID
from constants import CUSTOM_IMAGE_ALPINE_URL
from constants import CUSTOM_IMAGE_DEBIAN_URL
from contextlib import contextmanager
from datetime import datetime
from datetime import timedelta
from events import trigger
from itertools import combinations
from paramiko import ECDSAKey
from pathlib import Path
from resources import CustomImage
from resources import FloatingIP
from resources import LoadBalancer
from resources import Network
from resources import Router
from resources import Server
from resources import ServerGroup
from resources import Volume
from util import extract_short_error
from util import global_run_id
from util import in_parallel
from util import is_matching_slug
from util import is_present_in_zone
from util import setup_lbaas_backend
from util import wait_for_load_balancer_ready
from xdist import is_xdist_master
from xdist import is_xdist_worker

# The available zones
ZONES = (
    'rma1',
    'lpg1',
)

# The following images are considered common and are tested more thoroughly
COMMON = (
    'debian',
    'ubuntu',
    'centos',
)

# The following images are excluded from automatic testing
EXCLUDE = (
    'fcos',
    'opnsense',
    'pfsense',
)

# Function names containing this expression are tested with all/common images
generatable_fn = re.compile(r'_(?P<kind>all|common)_images($|_)')


def pytest_addoption(parser):
    """ Additional CLI options for pytest """

    parser.addoption(
        '--ssh-key',
        action='append',
        default=[],
        help='Additional SSH public key file to inject into test servers',
    )

    parser.addoption(
        '--default-image',
        action='store',
        default='debian-13',
        help='Default image slug to use for tests',
    )

    parser.addoption(
        '--default-image-only',
        action='store_true',
        default=False,
        help='Only test the default image',
    )

    parser.addoption(
        '--exclude-image',
        action='append',
        default=[],
        help="Exclude images matching the given slug from tests",
    )

    parser.addoption(
        '--zone',
        action='store',
        default=random.choice(ZONES),
        choices=ZONES,
        type=str.lower,
        help="Zone to run the tests in (defaults to a random zone)",
    )

    parser.addoption(
        '--username',
        action='store',
        default=None,
        help="Username used for custom images"
    )

    parser.addoption(
        '--interactive-tests',
        action='store_true',
        default=False,
        help='Also run interactive tests.'
    )

    parser.addoption(
        '--interactive-tests-only',
        action='store_true',
        default=False,
        help='Only run interactive tests.'
    )


def pytest_sessionstart(session):
    """ Processes the options and caches them for later use. """

    zone = session.config.option.zone
    api = API(scope='session', zone=zone, read_only=True)

    # Request the available images via REST
    images = api.get('/images').json()

    # Allow the manual selection of custom images, by pretending those are
    # normal images (they are otherwise skipped).
    for custom in api.get('/custom-images').json():
        images.append({
            'slug': f'custom:{custom["slug"]}',
            'name': custom["name"],
            'zones': custom["zones"],
        })

    default_image = session.config.option.default_image
    default_only = session.config.option.default_image_only

    # The default image is matched exactly, because there can only be one
    default = next(i for i in images if i['slug'] == default_image)

    # Additionally excluded images
    exclude = session.config.option.exclude_image

    if default_only:
        images = [default]
        common = [default]
    else:

        # Exclude custom images
        images = [i for i in images if not i['slug'].startswith('custom:')]

        # Exclude certain images
        images = [i for i in images if not is_matching_slug(i, EXCLUDE)]

        # Exclude all manually excluded images
        images = [i for i in images if not is_matching_slug(i, exclude)]

        # Include only images present in the given zone
        images = [i for i in images if is_present_in_zone(i, zone)]

        # Select common images
        common = [i for i in images if is_matching_slug(i, COMMON)]

    session.config.option.all_images = images
    session.config.option.common_images = common
    session.config.option.default_image = default

    if is_xdist_master(session):
        os.environ['PYTEST_XDIST_MASTER'] = '1'

    if is_xdist_worker(session):
        # This has to be set explicitly, as the environment is inherited from
        # the master, where PYTEST_XDIST_MASTER is set to 1.
        os.environ['PYTEST_XDIST_MASTER'] = '0'

        return

    # Announce the start of a test-run.
    trigger(event='run.start', run_id=global_run_id())

    # Cleanup what other tests may have left behind, if they got killed
    API(scope=None, zone=zone, read_only=False).cleanup(
        limit_to_scope=False, limit_to_process=False)


def pytest_sessionfinish(session, exitstatus):
    """ Clear up any remaining resources. """

    if is_xdist_worker(session):
        return

    # Cleanup what pytest-xdist workers may have left behind
    zone = session.config.option.zone

    API(scope=None, zone=zone, read_only=False).cleanup(
        limit_to_scope=False, limit_to_process=False)

    # Announce the end of a test-run.
    trigger(
        event='run.end',
        result=exitstatus == 0 and 'success' or 'failure',
        run_id=global_run_id()
    )

    # Remove older locks (removing all might break concurrent test runs).
    horizon = datetime.now() - timedelta(hours=12)

    for file in Path(LOCKS_PATH).glob('*.lock'):
        if datetime.fromtimestamp(file.stat().st_mtime) < horizon:
            file.unlink()


def pytest_generate_tests(metafunc):
    """ Automatically generate the 'image' fixture for tests requesting it.


    If the test or fixture simply includes the 'image' fixture, the default
    image is used. If the test or fixture contains any of the following
    strings in the name, the fixture is automatically parameterise to include
    all or common images:

    * all_images
    * common_images

    For example, a test written as follows, will be called once for each
    common image:

        def test_common_images_have_systemd(create_server, image):
            server = create_server(image=image)
            server.assert_run('command -v systemctl')

    This could be paramterised directly on the fixture, but this way we can
    dynamically control the list of servers through CLI parameters.

    For example, we can limit all tests to a single image as follows:

        py.test --default-image centos-8 --default-image-only

    """

    function_name = metafunc.function.__name__

    if 'image' not in metafunc.fixturenames:

        # If the function was named according to the schema, but the image
        # parameter was not used, we should fail. It is easy to make that
        # mistake which would lead to wrong assumptions
        assert 'all_images' not in function_name
        assert 'common_images' not in function_name

        return

    match = generatable_fn.search(function_name)

    if match:
        attrib = f'{match.group("kind")}_images'  # all_images, common_images
        images = getattr(metafunc.config.option, attrib)
    else:
        images = [metafunc.config.option.default_image]

    metafunc.parametrize(
        'image', images, scope='session', ids=lambda i: i['slug']
    )


def pytest_report_header(config, start_path):
    """ Announces test parameters in the session header. """

    # Announce the API parameters
    print("api:", API_URL)
    print("runner-id:", RUNNER_ID)
    print("zone:", config.option.zone)

    # Announce the selected images
    images = config.option.all_images
    common = config.option.common_images
    default = config.option.default_image

    other = [i for i in images if i not in common]

    if config.option.default_image_only:
        print("image:", default['name'])
    else:
        print("default image:", default['name'])

    if common != [default]:
        print("common images:", ', '.join(i['name'] for i in common))

    if other:
        print("other images:", ', '.join(i['name'] for i in other))


def pytest_collection_modifyitems(session, config, items):
    """ Sort the tests by filename, test-name, and id. """

    def sort_key(item):
        return item.fspath, item.name

    skip_interactive = pytest.mark.skip(reason='Not running interactive tests')
    skip_non_interactive = pytest.mark.skip(
        reason='Not running non-interactive tests'
    )

    for item in items:
        if 'interactive' in item.keywords:
            if not (config.getoption("--interactive-tests")
                    or config.getoption('--interactive-tests-only')):
                item.add_marker(skip_interactive)
        else:
            if config.getoption('--interactive-tests-only'):
                item.add_marker(skip_non_interactive)

    items.sort(key=sort_key)


def pytest_runtest_logstart(nodeid, location):
    """ Announce the name of the test, before any fixtures are loaded. """

    # Masters get logs from workers, which we don't want to trigger on.
    if os.environ.get('PYTEST_XDIST_MASTER') == '1':
        return

    trigger('test.start', name=nodeid)


def pytest_runtest_logreport(report):
    """ Announce various steps a single tests passes. """

    # Masters get logs from workers, which we don't want to trigger on.
    if os.environ.get('PYTEST_XDIST_MASTER') == '1':
        return

    trigger(
        f'test.{report.when}',
        name=report.nodeid,
        outcome=report.outcome,
        error=report.longreprtext,
        short_error=extract_short_error(report.longreprtext),
    )


@pytest.fixture(scope='session')
def random_ssh_key():
    """ A random SSH key used to communicate with launched servers. """

    yield ECDSAKey.generate()


@pytest.fixture(scope='session')
def public_key(random_ssh_key):
    """ The public part of the random SSH key in base64. """

    yield f'ecdsa-sha2-nistp256 {random_ssh_key.get_base64()}'


@pytest.fixture(scope='session')
def zone(request):
    return request.config.option.zone


@pytest.fixture(scope='session')
def region(zone):
    return zone.rstrip('0123456789')


@pytest.fixture(scope='session', autouse=True)
def all_public_keys(request, public_key):
    """ A list of all public keys used on the server.

    This includes the randomly generated key, as well as any additonal SSH keys
    passed via `--ssh-key`.

    This fixture is autoused because it is necessary for all new servers. We
    might otherwise lazy load it during parallel creation of servers which
    would result in an error.

    """
    result = [public_key]

    for path in request.config.option.ssh_key:
        with open(path, 'r') as f:
            result.append(f.read().strip())

    return result


@pytest.fixture(scope='session', autouse=True)
def session_api(request):
    """ An API instances whose resources are cleaned up after each session.

    Note: autouse is set to True, as this ensures that these fixtures are
    created before - and deleted after - manually requested fixtures.

    """

    zone = request.session.config.option.zone
    api = API(scope='session', zone=zone, read_only=False)

    yield api

    api.cleanup(limit_to_process=True, limit_to_scope=True)


@pytest.fixture(scope='function', autouse=True)
def function_api(request):
    """ An API instances whose resources are cleaned up after each test.

    Note: autouse is set to True, as this ensures that these fixtures are
    created before - and deleted after - manually requested fixtures.

    """

    zone = request.session.config.option.zone
    api = API(scope='function', zone=zone, read_only=False)

    yield api

    api.cleanup(limit_to_process=True, limit_to_scope=True)


@pytest.fixture(scope='function')
def api(function_api):
    """ An alias for function_api. """

    yield function_api


@pytest.fixture(scope='function')
def create_server(request, function_api, image):
    """ Factory to launch function scoped VMs. """

    return Server.factory(
        request=request,
        api=function_api,
        image=image['slug']
    )


@pytest.fixture(scope='session')
def create_server_for_session(request, session_api):
    """ Factory to launch session scoped VMs. """

    return Server.factory(
        request=request,
        api=session_api
    )


@pytest.fixture(scope='session')
def prober(create_server_for_session):
    """ Server acting as a jump-host for servers without public IP address. """

    return create_server_for_session(
        image='debian-13', use_private_network=True)


@pytest.fixture(scope='function')
def server(create_server, image):
    """ Simple small default server with only public networking (v4 and v6).

    """
    return create_server(image=image['slug'])


@pytest.fixture(scope='function')
def server_with_private_net(create_server, image):
    """ Default server with private network. """

    return create_server(image=image['slug'], use_private_network=True)


@pytest.fixture(scope='function')
def two_servers_in_same_subnet(create_server, prober, image):
    """ Tries to find two servers in the same subnet.

    This is not straight-forward as we have no way of requesting two servers
    to be in the same subnet. However, we have a limited number of subnets
    and can therefore most likely find a solution within a few tries.

    Connections to the servers are done via a jumphost to avoid any
    interference with the public network for sensitive networking
    tests.

    """

    # How many servers to launch at once. As we add more public subnets,
    # this number should be increased.
    parallel = 6

    # How many times to try launching a set of servers
    tries = 4

    def network_id(server):
        targets = (i for i in server.interfaces if i['type'] == 'public')
        return next(i['network']['uuid'] for i in targets)

    def two_in_same_subnet(servers):
        for a, b in combinations(servers, 2):
            if network_id(a) == network_id(b):
                return a, b

        return None, None

    # Ignore assertion errors during server creation, as we don't want
    # flakiness to stop us from finding two servers (we will abort if no server
    # was created, which would indicate a more serious problem).
    def try_create_server(**args):
        try:
            return create_server(**args)
        except AssertionError:
            return None

    for _ in range(tries):

        server_args = {
            'image': image['slug'],
            'use_public_network': True,
            'use_private_network': True,
            'jump_host': prober,
        }

        servers = in_parallel(try_create_server, instances=(
            {'name': f's{n}', **server_args} for n in range(1, parallel + 1)
        ))

        # Fail of no servers can be created
        servers = [s for s in servers if s is not None]
        assert servers

        a, b = two_in_same_subnet(servers)

        for s in servers:
            if s is not a and s is not b:
                s.delete()

        if a and b:
            return a, b

    raise RuntimeError("Failed to find two servers in the same subnet")


@pytest.fixture(scope='function')
def create_floating_ip(request, function_api, region):
    """ Factory to launch function scoped Floating IPs. """

    return FloatingIP.factory(
        request=request,
        api=function_api,
        region=region
    )


@pytest.fixture(scope='function')
def floating_ipv4(create_floating_ip):
    """ Floating IPv4 address. """

    return create_floating_ip(ip_version=4)


@pytest.fixture(scope='function')
def floating_ipv6(create_floating_ip):
    """ Floating IPv6 address. """

    return create_floating_ip(ip_version=6)


@pytest.fixture(params=[4, 6], ids=['IPv4', 'IPv6'], scope='function')
def floating_ip(request, create_floating_ip):
    """ Parameterised Floating IPs for v4 and v6. """

    return create_floating_ip(ip_version=request.param)


@pytest.fixture(scope='function')
def floating_network(create_floating_ip):
    """ A floating network (IPv6 only), with a /56 prefix. """

    return create_floating_ip(ip_version=6, prefix_length=56)


@pytest.fixture(scope='function')
def create_volume(request, function_api, zone):
    """ Factory to launch function scoped volumes. """

    return Volume.factory(
        request=request,
        api=function_api,
        zone=zone
    )


@pytest.fixture(scope='function')
def ssd_volume(create_volume):
    """ Additional SSD volume. """

    return create_volume(size=50, volume_type='ssd')


@pytest.fixture(scope='function')
def bulk_volume(create_volume):
    """ Additional bulk volume. """

    return create_volume(size=100, volume_type='bulk')


@pytest.fixture(params=['ssd', 'bulk'], scope='function')
def volume(request, create_volume):
    """ Parameterised volume for SSD and bulk. """

    return create_volume(size=100, volume_type=request.param)


@pytest.fixture(scope='function')
def create_server_group(request, function_api, zone):
    """ Factory to launch function scoped server groups. """

    return ServerGroup.factory(
        request=request,
        api=function_api,
        zone=zone,
        name=f'test-group-{secrets.token_hex(8)}'
    )


@pytest.fixture(scope='function')
def server_group(create_server_group):
    """ Function scoped server group. """

    return create_server_group()


@pytest.fixture(scope='function')
def create_private_network(request, function_api, zone):
    """ Factory to launch function scoped private networks. """

    return Network.factory(
        request=request,
        api=function_api,
        zone=zone,
        name=f'test-{secrets.token_hex(8)}',
        auto_create_ipv4_subnet=False
    )


@pytest.fixture(scope='function')
def private_network(create_private_network):
    """ A function scoped private network. """

    return create_private_network()


@pytest.fixture(scope='session', params=['raw', 'qcow2', 'iso'])
def custom_alpine_image(request, upload_custom_image):
    """ A session scoped custom Alpine image. """

    return upload_custom_image(
        img_name='Alpine',
        img=CUSTOM_IMAGE_ALPINE_URL,
        firmware_type='bios',
        fmt=request.param
    )


@pytest.fixture(scope='session', params=['raw', 'qcow2'])
def custom_debian_uefi_image(request, upload_custom_image):
    """ A session scoped custom Debian UEFI image. """

    return upload_custom_image(
        img_name='Debian UEFI',
        img=CUSTOM_IMAGE_DEBIAN_URL,
        firmware_type='uefi',
        fmt=request.param
    )


@pytest.fixture(scope='session')
def upload_custom_image(request, session_api, zone):
    """ Factory to upload a custom image and receive a reference to it. """

    def factory(img_name, img, firmware_type, fmt):

        fmt = fmt
        url = f'{img}.{fmt}'

        # All images are expanded to raw and then hashed, so the hash is not
        # per-format, but always refers to raw.
        md5 = requests.get(f'{img}.{fmt}.md5').text.strip()
        sha256 = requests.get(f'{img}.{fmt}.sha256').text.strip()

        image = CustomImage(
            request=request,
            api=session_api,
            zones=(zone, ),
            name=img_name,
            slug=f'custom-{secrets.token_hex(8)}',
            url=url,
            source_format=fmt,
            user_data_handling='extend-cloud-config',
            firmware_type=firmware_type
        )

        image.create()

        if image.progress['status'] == 'failed':
            raise RuntimeError(f"Failed to import {url}")

        if image.checksums['md5'] != md5:
            raise RuntimeError(
                f"Wrong MD5 for {url}: '{md5}', "
                f"expected '{image.checksums['md5']}'"
            )

        if image.checksums['sha256'] != sha256:
            raise RuntimeError(
                f"Wrong SHA-256 for {url}: '{sha256}', "
                f"expected '{image.checksums['sha256']}'"
            )

        return image

    return factory


@pytest.fixture(scope='function')
def create_load_balancer(request, function_api, zone):
    """ Factory to create a load balancer. """

    def factory(name='load-balancer', frontend_subnet=None):

        vip_addresses = (
            [{'subnet': frontend_subnet.uuid}] if frontend_subnet else None
        )

        lb = LoadBalancer(
            request,
            function_api,
            name=name,
            zone=zone,
            vip_addresses=vip_addresses,
        )
        lb.create()
        return lb

    return factory


@pytest.fixture(scope='function')
def create_backend_server(prober, create_server, image):

    def factory(private_network, name='backend', ssl=False, protocol='tcp'):

        backend = create_server(
            name=name,
            image=image,
            use_public_network=False,
            use_private_network=True,
            jump_host=prober,
        )

        setup_lbaas_backend(
            backend,
            private_network,
            ssl,
            protocol,
        )

        return backend

    return factory


@pytest.fixture(scope='function')
def create_load_balancer_scenario(request, function_api, zone, prober, image,
                                  create_load_balancer, create_backend_server,
                                  create_private_network):
    """ Factory to create a load balancer scenario setup.

    The scenario includes:
    * A load balancer on a public or private frontend network
    * Listener with one listening TCP port
    * A pool with a configurable distribution algorithm
    * One or more backend servers, setup with a test HTTP server
    * A private network connecting the load balancer and the backend servers
    * An optional health monitor

    """

    def factory(num_backends,
                algorithm,
                port,
                health_monitor_type,
                ssl,
                allowed_cidrs,
                pool_protocol,
                listener_protocol='tcp',
                name='lb',
                frontend_subnet=None,
                health_monitor_http_config=None,
                prober=prober,
                ):

        if port is None:
            port = 443 if ssl else 80

        # Create load balancer
        load_balancer = create_load_balancer(
            name=name,
            frontend_subnet=frontend_subnet,
        )

        # Create a private network with a subnet and attach it to the backend
        # servers and start a simple webserver on the backend
        private_network = create_private_network(auto_create_ipv4_subnet=True)

        # Create backend servers
        backends = in_parallel(create_backend_server, (
            {
                'name': f'backend{i + 1}',
                'private_network': private_network,
                'ssl': ssl,
                'protocol': pool_protocol,
            }
            for i in range(num_backends)
        ))

        # Wait for the load balancer to be running.
        load_balancer.wait_for('running', seconds=120)

        # Create a backend pool
        pool = load_balancer.add_pool(f'{name}-pool', algorithm, pool_protocol)
        for backend in backends:
            load_balancer.add_pool_member(pool, backend, private_network)

        # Create a listener on the load balancer
        listener = load_balancer.add_listener(
            pool,
            port,
            allowed_cidrs,
            protocol=listener_protocol,
            name=f'{name}-port-{port}',
        )

        # Create a health monitor
        if health_monitor_type:
            load_balancer.add_health_monitor(pool, health_monitor_type,
                                             health_monitor_http_config)

        wait_for_load_balancer_ready(load_balancer, prober, port, ssl,
                                     listener_protocol)

        return load_balancer, listener, pool, backends, private_network

    return factory


@pytest.fixture(scope='session')
def suspend_capture(pytestconfig):
    """ Fixture to suspend input/output captureing by pytest. This is useful to
        allow interactive testing with console input/output.
    """

    cm = pytestconfig.pluginmanager.getplugin('capturemanager')

    @contextmanager
    def suspend_guard():
        cm.suspend_global_capture(in_=True)
        try:
            yield
        finally:
            cm.resume_global_capture()

    yield suspend_guard


@pytest.fixture(scope='function')
def create_router(request, function_api, zone):
    """ Factory to create a router. """

    def factory(name='router', internet_gateway=False):
        router = Router(
            request=request,
            api=function_api,
            name=name,
            zone=zone,
            internet_gateway=internet_gateway,
        )
        router.create()
        return router

    return factory


@pytest.fixture(scope='function')
def router(create_router):
    """ Default router, internet gateway disabled. """

    return create_router(name='router')


@pytest.fixture(scope='function')
def internet_gateway(create_router):
    """ Default Internet Gateway. """

    return create_router(name='internet_gateway', internet_gateway=True)


@pytest.fixture(scope='function')
def create_jumphost(create_server, image, zone):
    """ Factory to create a jumphost. """

    def factory(private_networks=[]):
        interfaces = [{'network': 'public'}]
        jumphost = create_server(
            name='jumphost',
            image=image,
            zone=zone,
            interfaces=interfaces,
        )

        # Add private networks and start dhcp
        for net in private_networks:
            interfaces.append({'network': net.uuid})

        jumphost.update(interfaces=interfaces)

        for index in range(1, len(interfaces)):
            jumphost.enable_dhcp_in_networkd(
                interface=jumphost.interfaces[index],
                use_routes='false',
            )

        return jumphost

    return factory
